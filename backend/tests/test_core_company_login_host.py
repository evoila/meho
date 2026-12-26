# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``meho-host company-login`` in the core pod (#8512), against a fake Keycloak.

The fake is the one of ``test_core_company_login.py``. ``meho-host`` itself is
tested in ``deploy/linux-server/tests/test_meho_host_company_login.py``, and a
real Keycloak in ``tests/integration/test_core_company_login_keycloak.py``.
"""

from __future__ import annotations

import io
import json
import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select

from meho_backplane.audit_query import query_audit
from meho_backplane.audit_query.schemas import AuditQueryFilters
from meho_backplane.core import company_login_host as host
from meho_backplane.core.company_login import SECRET_ENV
from meho_backplane.core.company_login_audit import AUDIT_PATH, tenants_of_groups
from meho_backplane.core.keycloak import Plan, RealmStageError, Reply, finish_realm, group_lookup
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.settings import get_settings
from tests.test_chart_core_bootstrap import _CORE_ON, _env, _job, _render
from tests.test_core_company_login import (
    _DISCOVERY,
    _FOUND,
    _SECRET,
    CompanyKeycloak,
    public_dns,
)
from tests.test_core_keycloak_stage import (
    _ENV,
    _REALM_FILE,
    FakeStore,
    _plan,
    _realm_as_imported,
)

_ADMIN_SECRET = _ENV["MEHO_REALM_ADMIN_CLIENT_SECRET"]
_ADDRESS_WITH_PASSWORD = "https://user:made-up-pass@idp.test/x"  # trufflehog:ignore
_OPTIONS = [
    f"--discovery-url={_DISCOVERY}",
    "--client-id=meho-keycloak",
    "--group=Ops=MEHO-Operators",
    "--group=Readers=MEHO-Readers",
]
# The role groups of a second tenant, as the realm stage names them.
_OTHER_TENANT = "MEHO-acme-Operators"
_OTHER_ID = uuid.UUID("99999999-2222-4333-8444-555555555555")
_TENANT_ID = uuid.UUID(_ENV["MEHO_REALM_TENANT_ID"])
_WHO = ["--by=alice", "--host=meho-node-1"]


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin every env var the settings need, so the test database opens."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    public_dns(monkeypatch)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def kc() -> CompanyKeycloak:
    fake = CompanyKeycloak(bootstrap=None)
    fake.import_realm(_realm_as_imported())
    fake.groups[_OTHER_TENANT] = {
        "id": "acme-operators",
        "name": _OTHER_TENANT,
        "attributes": {"meho_tenant": [f"{_OTHER_ID}:acme:Operators"]},
    }
    return fake


async def _act(kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(_SECRET + "\n"))
    action, *rest = args
    who = [] if action == "status" else _WHO
    parsed = host._parser().parse_args([action, *who, *rest])
    return await host._run(kc, parsed, _ADMIN_SECRET, "meho-admin")


async def _audit_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(AuditLog))).scalars().all())


def _writes(kc: CompanyKeycloak) -> list[tuple[str, str]]:
    # import-config reads the discovery document; it changes nothing.
    return [(m, p) for m, p in kc.calls if m != "GET" and not p.endswith("/import-config")]


async def test_on_sets_up_the_login_and_keeps_the_password_form(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    assert await _act(kc, monkeypatch, "on", *_OPTIONS) == host.EXIT_DONE

    provider = kc.providers["company"]
    assert provider["enabled"] is True
    assert provider["displayName"] == "Company account"
    assert provider["config"]["clientSecret"] == _SECRET
    assert set(kc.mappers()) == {"meho-group-Ops", "meho-group-Readers"}
    assert kc.default_provider() is None
    out, err = capfd.readouterr()
    assert "[ok]   Keycloak has the company login Company account" in out
    assert _SECRET not in out + err
    assert _ADMIN_SECRET not in out + err


async def test_a_second_run_changes_nothing(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    await _act(kc, monkeypatch, "on", *_OPTIONS)
    before = kc.state()
    capfd.readouterr()

    assert await _act(kc, monkeypatch, "on", *_OPTIONS) == host.EXIT_DONE

    assert kc.state() == before
    assert not re.search("created|updated|removed", capfd.readouterr().out)


async def test_the_next_update_changes_nothing(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The values file, through the chart, gives the bootstrap Job the same plan."""
    options = [*_OPTIONS, '--group=Grüße "a=b" #x=MEHO-Admins', "--auto-redirect=on"]
    await _act(kc, monkeypatch, "on", *options)
    args = host._parser().parse_args(["values", *options])
    file = tmp_path / "values-company-login.json"
    file.write_text(json.dumps(host.helm_values(host._plan(args)), indent=2, ensure_ascii=False))

    job = _job(_render(*_CORE_ON, "-f", str(file)))
    assert job is not None
    env = _env(job)

    assert env[SECRET_ENV]["valueFrom"] == {
        "secretKeyRef": {"name": host.KUBE_OBJECT_NAME, "key": host.KUBE_OBJECT_FIELD}
    }
    rendered = Plan.model_validate_json(env["MEHO_CORE_KEYCLOAK_PLAN"]["value"]).company_login
    assert rendered == host._plan(args)
    login = ("providers", "provider_mappers", "auth_configs", "redirector")
    before = {key: kc.state()[key] for key in login}
    plan = _plan(_REALM_FILE, company_login=rendered.model_dump())
    await finish_realm(plan, {**_ENV, SECRET_ENV: _SECRET}, kc, FakeStore())
    assert {key: kc.state()[key] for key in login} == before


@pytest.mark.parametrize("already_on", ["no", "same address", "other address"])
@pytest.mark.parametrize(
    ("reply", "group", "message"),
    [
        (Reply(400, {"errorMessage": "no answer"}), "MEHO-Readers", "cannot read the discovery"),
        (Reply(200, ["x"]), "MEHO-Readers", "is not a JSON object"),
        (Reply(200, {"issuer": "x"}), "MEHO-Readers", "publishes no signing keys"),
        (RealmStageError("Keycloak request failed: ReadTimeout"), "MEHO-Readers", "ReadTimeout"),
        (Reply(200, dict(_FOUND)), "MEHO-Nobody", "names the group MEHO-Nobody"),
    ],
    ids=["refused", "odd-answer", "no-keys", "timeout", "unknown-group"],
)
async def test_wrong_input_leaves_keycloak_as_it_was(
    kc: CompanyKeycloak,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    already_on: str,
    reply: Reply | RealmStageError,
    group: str,
    message: str,
) -> None:
    # The update Job goes on with saved addresses of the same discovery
    # address; this command must not.
    if already_on != "no":
        await _act(kc, monkeypatch, "on", *_OPTIONS)
    if already_on == "other address":
        kc.providers["company"]["config"]["metadataDescriptorUrl"] = "https://old.test/x"
    rows = len(await _audit_rows())
    before = kc.state()
    kc.calls.clear()
    kc.discovery = reply

    code = await _act(kc, monkeypatch, "on", *_OPTIONS, f"--group=More={group}")

    assert code == host.EXIT_FAILED
    assert kc.state() == before
    assert _writes(kc) == []
    err = capfd.readouterr().err
    assert message in err
    assert err.count("[FAIL]") == 1
    assert "Nothing was changed." in err
    assert _SECRET not in err
    assert len(await _audit_rows()) == rows


async def test_on_needs_the_company_login_also_when_it_goes_down_after_the_checks(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    await _act(kc, monkeypatch, "on", *_OPTIONS)
    before = kc.state()

    async def checked(*_: object) -> None:
        kc.discovery = RealmStageError("Keycloak request failed: ReadTimeout")

    monkeypatch.setattr(host, "check_company_login", checked)

    assert await _act(kc, monkeypatch, "on", *_OPTIONS, "--group=New=MEHO-Admins") == 3

    assert kc.state() == before
    out, err = capfd.readouterr()
    assert "kept the saved addresses" not in out
    assert "Nothing was changed." in err


async def test_each_change_is_in_the_audit_of_each_tenant_with_its_own_lines_only(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    acme = f"--group=Acme={_OTHER_TENANT}"
    platform = "--group=Root=MEHO-Platform-Admins"
    address = f"--discovery-url={_DISCOVERY}?key=made-up-query"
    # The fake knows one discovery address only.
    monkeypatch.setattr(
        kc,
        "_post",
        lambda path, body, params, post=kc._post: post(
            path, {**body, "fromUrl": _DISCOVERY} if "fromUrl" in body else body, params
        ),
    )
    for args in (["on", *_OPTIONS, acme, platform, address], ["redirect", "on"], ["off"]):
        assert await _act(kc, monkeypatch, *args) == host.EXIT_DONE
    out = capfd.readouterr().out
    assert out.count("[ok]   wrote audit rows (one per tenant)") == 3
    assert "alice on meho-node-1 ran company-login off" in out

    ours = {"Ops": "MEHO-Operators", "Readers": "MEHO-Readers"}
    lines = {
        _TENANT_ID: ours,
        _OTHER_ID: {"Acme": _OTHER_TENANT},
        None: {"Root": "MEHO-Platform-Admins"},
    }
    rows = await _audit_rows()
    assert len(rows) == 9
    for tenant_id, own in lines.items():
        found = {r.payload["action"]: r for r in rows if r.tenant_id == tenant_id}
        groups = {
            action: (r.payload["company_groups_before"], r.payload["company_groups"])
            for action, r in found.items()
        }
        assert groups == {"on": ({}, own), "redirect": (own, own), "off": (own, {})}
        for row in found.values():
            assert (row.operator_sub, row.status_code) == ("system:meho-host", 200)
            assert (row.payload["linux_user"], row.payload["host"]) == ("alice", "meho-node-1")
            assert (row.payload["result"], row.payload["keycloak_changed"]) == ("ok", True)
        assert found["on"].payload["settings"] == {
            "discovery_url": _DISCOVERY,
            "client_id": "meho-keycloak",
            "groups_claim": "groups",
            "auto_redirect": False,
        }
        assert found["redirect"].payload["settings"] == {"auto_redirect": True}
    everything = json.dumps([row.payload for row in rows])
    for secret in (_SECRET, _ADMIN_SECRET, "made-up-query"):
        assert secret not in everything

    filters = AuditQueryFilters(op_id=AUDIT_PATH)
    async with get_sessionmaker()() as session:
        for tenant, wanted in ((_TENANT_ID, 3), (_OTHER_ID, 3), (uuid.uuid4(), 0)):
            result = await query_audit(filters, tenant_id=tenant, session=session)
            assert len(result.rows) == wanted


async def test_off_without_a_line_writes_one_row_without_a_tenant(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _act(kc, monkeypatch, "off") == host.EXIT_DONE
    [row] = await _audit_rows()
    assert row.tenant_id is None
    assert row.payload["keycloak_changed"] is False


_CHANGES = [["on", *_OPTIONS], ["redirect", "on"], ["off"]]


@pytest.mark.parametrize("args", _CHANGES, ids=lambda args: args[0])
async def test_no_success_without_the_audit_row(
    kc: CompanyKeycloak,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    args: list[str],
) -> None:
    if args[0] != "on":
        await _act(kc, monkeypatch, "on", *_OPTIONS)
    capfd.readouterr()

    async def broken(*_: object, **__: object) -> None:
        raise RuntimeError(f"disk full {_SECRET}")

    with monkeypatch.context() as patch:
        patch.setattr(host, "write_audit_rows", broken)
        assert await _act(kc, monkeypatch, *args) == host.EXIT_FAILED
    out, err = capfd.readouterr()
    assert "[ok]" not in out
    assert "the audit row could not be written (RuntimeError)" in err
    assert "Nothing was changed" not in err
    assert _SECRET not in out + err

    # The next run writes it.
    rows = len(await _audit_rows())
    assert await _act(kc, monkeypatch, *args) == host.EXIT_DONE
    assert len(await _audit_rows()) == rows + 1


@pytest.mark.parametrize("args", _CHANGES, ids=lambda args: args[0])
async def test_a_database_that_is_down_changes_nothing(
    kc: CompanyKeycloak,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    args: list[str],
) -> None:
    if args[0] != "on":
        await _act(kc, monkeypatch, "on", *_OPTIONS)
    before = kc.state()
    kc.calls.clear()

    async def down() -> None:
        raise OSError("connection refused")

    monkeypatch.setattr(host, "check_database", down)
    assert await _act(kc, monkeypatch, *args) == host.EXIT_FAILED

    assert _writes(kc) == []
    assert kc.state() == before
    err = capfd.readouterr().err
    assert "cannot reach the MEHO database" in err
    assert "Nothing was changed." in err


async def test_a_change_that_stops_half_way_is_in_the_audit(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    kc.times_out = lambda method, path: method == "POST" and path.endswith("/mappers")

    assert await _act(kc, monkeypatch, "on", *_OPTIONS) == host.EXIT_FAILED

    [row] = await _audit_rows()
    assert row.status_code == 500
    assert (row.payload["result"], row.payload["maybe_changed"]) == ("error", True)
    out, err = capfd.readouterr()
    assert "wrote audit row" in out
    assert "Keycloak has the company login" not in out
    assert "A part of the change may be made." in err


@pytest.mark.parametrize(("status", "rows"), [(400, 0), (502, 1)])
async def test_a_first_write_that_keycloak_refuses_changes_nothing(
    kc: CompanyKeycloak,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    status: int,
    rows: int,
) -> None:
    kc.answers = {("POST", "/instances"): Reply(status, None)}
    assert await _act(kc, monkeypatch, "on", *_OPTIONS) == host.EXIT_FAILED
    # A 5xx may come after the change, so it counts as one.
    assert len(await _audit_rows()) == rows
    assert ("Nothing was changed." in capfd.readouterr().err) is (rows == 0)


@pytest.mark.parametrize("reply", [Reply(500, None), Reply(200, []), Reply(200, None)])
async def test_a_tenant_that_cannot_be_read_stops_before_any_change(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, reply: Reply
) -> None:
    kc.answers = {("GET", f"/groups/{kc.groups['MEHO-Operators']['id']}"): reply}
    assert await _act(kc, monkeypatch, "on", *_OPTIONS) == host.EXIT_FAILED
    assert _writes(kc) == []
    assert await _audit_rows() == []


def _malformed_group_payloads(group_id: str) -> list[tuple[str, dict[str, object]]]:
    name = "MEHO-Operators"
    good = {"id": group_id, "name": name, "path": f"/{name}"}
    return [
        ("empty-dict", {}),
        ("empty-id", {"id": "", "name": name, "path": f"/{name}"}),
        ("non-string-id", {"id": 123, "name": name, "path": f"/{name}"}),
        ("wrong-id", {"id": "other-group-id", "name": name, "path": f"/{name}"}),
        ("missing-name-and-path", {"id": group_id}),
        ("empty-name", {"id": group_id, "name": ""}),
        ("wrong-name", {"id": group_id, "name": "MEHO-Readers"}),
        ("empty-path", {"id": group_id, "path": ""}),
        ("wrong-path", {"id": group_id, "path": "/MEHO-Readers"}),
        ("name-ok-but-empty-path", {"id": group_id, "name": name, "path": ""}),
        ("name-ok-but-wrong-path", {"id": group_id, "name": name, "path": "/MEHO-Readers"}),
        ("attributes-empty-list", {**good, "attributes": []}),
        ("attributes-empty-string", {**good, "attributes": ""}),
        ("attributes-string", {**good, "attributes": "bad"}),
        ("attributes-int", {**good, "attributes": 0}),
        ("attributes-bool", {**good, "attributes": False}),
        ("meho-tenant-none", {**good, "attributes": {"meho_tenant": None}}),
        (
            "meho-tenant-string",
            {**good, "attributes": {"meho_tenant": f"{_TENANT_ID}:main:Operators"}},
        ),
        ("meho-tenant-dict", {**good, "attributes": {"meho_tenant": {}}}),
        ("meho-tenant-empty-list", {**good, "attributes": {"meho_tenant": []}}),
        (
            "meho-tenant-multi-value",
            {
                **good,
                "attributes": {
                    "meho_tenant": [
                        f"{_TENANT_ID}:main:Operators",
                        f"{_OTHER_ID}:acme:Operators",
                    ]
                },
            },
        ),
        ("meho-tenant-item-none", {**good, "attributes": {"meho_tenant": [None]}}),
        ("meho-tenant-item-int", {**good, "attributes": {"meho_tenant": [123]}}),
        ("meho-tenant-item-dict", {**good, "attributes": {"meho_tenant": [{}]}}),
        ("meho-tenant-empty-string", {**good, "attributes": {"meho_tenant": [""]}}),
        ("meho-tenant-missing-uuid", {**good, "attributes": {"meho_tenant": [":main:Operators"]}}),
        (
            "meho-tenant-invalid-uuid",
            {**good, "attributes": {"meho_tenant": [f"not-a-uuid-{_SECRET}:main:Operators"]}},
        ),
    ]


@pytest.mark.parametrize(
    "case_index",
    range(len(_malformed_group_payloads("g"))),
    ids=[case_id for case_id, _ in _malformed_group_payloads("g")],
)
async def test_malformed_group_tenant_metadata_stops_before_any_change(
    kc: CompanyKeycloak,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    case_index: int,
) -> None:
    group_id = kc.groups["MEHO-Operators"]["id"]
    _, payload = _malformed_group_payloads(group_id)[case_index]
    before = kc.state()
    kc.answers = {("GET", f"/groups/{group_id}"): Reply(200, payload)}

    assert await kc.login("meho", "meho-admin", _ADMIN_SECRET)
    with pytest.raises(RealmStageError) as raised:
        await tenants_of_groups(kc, group_lookup(kc), {"MEHO-Operators"})
    assert _SECRET not in str(raised.value)

    kc.calls.clear()
    assert await _act(kc, monkeypatch, "on", *_OPTIONS) == host.EXIT_FAILED
    assert _writes(kc) == []
    assert kc.state() == before
    assert await _audit_rows() == []
    out, err = capfd.readouterr()
    assert "Nothing was changed." in err
    assert "[ok]" not in out
    assert _SECRET not in out + err
    assert _ADMIN_SECRET not in out + err


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"attributes": None},
        {"attributes": {}},
        {"attributes": {"platform_admin": ["true"]}},
    ],
    ids=["no-attributes-key", "attributes-none", "attributes-empty", "no-meho-tenant-key"],
)
@pytest.mark.parametrize(
    "identity",
    [
        {"name": "MEHO-Platform-Admins"},
        {"path": "/MEHO-Platform-Admins"},
        {"name": "MEHO-Platform-Admins", "path": "/MEHO-Platform-Admins"},
    ],
    ids=["name-only", "path-only", "name-and-path"],
)
async def test_legitimate_non_tenant_group_succeeds(
    kc: CompanyKeycloak,
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, object],
    identity: dict[str, str],
) -> None:
    group_id = kc.groups["MEHO-Platform-Admins"]["id"]
    kc.answers = {("GET", f"/groups/{group_id}"): Reply(200, {"id": group_id, **identity, **extra})}

    assert await kc.login("meho", "meho-admin", _ADMIN_SECRET)
    assert await tenants_of_groups(kc, group_lookup(kc), {"MEHO-Platform-Admins"}) == {
        "MEHO-Platform-Admins": frozenset()
    }

    options = [
        f"--discovery-url={_DISCOVERY}",
        "--client-id=meho-keycloak",
        "--group=Root=MEHO-Platform-Admins",
    ]
    assert await _act(kc, monkeypatch, "on", *options) == host.EXIT_DONE
    [row] = await _audit_rows()
    assert row.tenant_id is None
    assert row.payload["company_groups"] == {"Root": "MEHO-Platform-Admins"}


async def test_a_missing_right_names_the_role_and_changes_nothing(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    kc.forbidden = True
    for args in (["on", *_OPTIONS], ["redirect", "on"], ["off"], ["status"]):
        assert await _act(kc, monkeypatch, *args) == host.EXIT_FAILED
        out, err = capfd.readouterr()
        assert "manage-identity-providers" in err
        assert "[ok]" not in out
    assert _writes(kc) == []


async def test_a_failure_in_the_middle_does_not_say_nothing_changed(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    kc.times_out = lambda method, path: method == "POST" and path.endswith("/mappers")

    assert await _act(kc, monkeypatch, "on", *_OPTIONS) == host.EXIT_FAILED

    err = capfd.readouterr().err
    assert "A part of the change may be made." in err
    assert "Nothing was changed" not in err
    kc.times_out = None
    assert await _act(kc, monkeypatch, "on", *_OPTIONS) == host.EXIT_DONE


async def test_the_redirect_works_while_the_company_login_is_down(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    await _act(kc, monkeypatch, "on", *_OPTIONS)
    before = kc.state()
    kc.discovery = RealmStageError("Keycloak request failed: ReadTimeout")

    assert await _act(kc, monkeypatch, "redirect", "on") == host.EXIT_DONE
    assert kc.default_provider() == "company"
    assert await _act(kc, monkeypatch, "redirect", "off") == host.EXIT_DONE
    assert kc.default_provider() is None
    assert kc.state() == before


async def test_redirect_needs_a_login_that_is_on(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    assert await _act(kc, monkeypatch, "redirect", "on") == host.EXIT_FAILED
    await _act(kc, monkeypatch, "on", *_OPTIONS)
    await _act(kc, monkeypatch, "off")
    kc.calls.clear()
    assert await _act(kc, monkeypatch, "redirect", "on") == host.EXIT_FAILED
    assert _writes(kc) == []
    assert "Keycloak has no company login that is on" in capfd.readouterr().err


async def test_off_takes_its_people_out_and_leaves_everyone_else(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    await _act(kc, monkeypatch, "on", *_OPTIONS)
    await _act(kc, monkeypatch, "redirect", "on")
    # More people than one page of Keycloak's member list.
    for number in range(150):
        kc.person(f"reader-{number}", ["MEHO-Readers"], linked=True)
    # jane also has a group of a second tenant that this login does not give.
    kc.person("jane", ["MEHO-Operators", _OTHER_TENANT], linked=True)
    kc.person("local", ["MEHO-Operators"], linked=False)
    # The first admin linked the company login, but has a Keycloak password.
    kc.person("first-admin", ["MEHO-Operators"], linked=True)
    kc.with_password = {"local", "first-admin"}

    for _ in range(2):
        assert await _act(kc, monkeypatch, "off") == host.EXIT_DONE

        assert kc.providers["company"]["enabled"] is False
        assert kc.providers["company"]["config"]["clientSecret"] == _SECRET
        assert kc.default_provider() is None
        assert all(kc.users[f"reader-{number}"]["groups"] == [] for number in range(150))
        assert kc.users["jane"]["groups"] == [_OTHER_TENANT]
        assert kc.users["local"]["groups"] == ["MEHO-Operators"]
        assert kc.users["first-admin"]["groups"] == ["MEHO-Operators"]

    assert "their accounts and the settings of the login stay" in capfd.readouterr().out
    assert await _act(kc, monkeypatch, "on", *_OPTIONS) == host.EXIT_DONE
    assert kc.providers["company"]["enabled"] is True


async def test_off_that_stops_half_way_is_finished_at_the_next_run(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    await _act(kc, monkeypatch, "on", *_OPTIONS)
    kc.person("jane", ["MEHO-Operators"], linked=True)
    kc.times_out = lambda method, path: path.endswith("/members")

    assert await _act(kc, monkeypatch, "off") == host.EXIT_FAILED
    out, err = capfd.readouterr()
    assert "A part of the change may be made." in err
    assert "nobody can log in" not in out

    kc.times_out = None
    assert await _act(kc, monkeypatch, "off") == host.EXIT_DONE
    assert kc.users["jane"]["groups"] == []


async def test_off_without_a_login_changes_nothing(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    assert await _act(kc, monkeypatch, "off") == host.EXIT_DONE
    assert _writes(kc) == []
    assert "Keycloak has no company login" in capfd.readouterr().out


async def test_a_second_tenant_gets_its_own_people(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    kc.person("ann", [_OTHER_TENANT], linked=True)
    kc.person("bob", ["MEHO-Operators"], linked=True)
    await _act(kc, monkeypatch, "on", *_OPTIONS, f"--group=Acme={_OTHER_TENANT}")
    assert kc.mappers()["meho-group-Acme"]["config"]["group"] == f"/{_OTHER_TENANT}"

    # The line of the second tenant goes away: only its people lose their group.
    await _act(kc, monkeypatch, "on", *_OPTIONS)

    assert kc.users["ann"]["groups"] == []
    assert kc.users["bob"]["groups"] == ["MEHO-Operators"]


async def test_status(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    async def status() -> str:
        capfd.readouterr()
        kc.calls.clear()
        assert await _act(kc, monkeypatch, "status") == host.EXIT_DONE
        assert _writes(kc) == []
        return capfd.readouterr().out

    assert await status() == "Company login:      off, never set up\n"
    await _act(kc, monkeypatch, "on", *_OPTIONS)
    await _act(kc, monkeypatch, "redirect", "on")
    assert await status() == (
        "Company login:      on\n"
        f"Discovery address:  {_DISCOVERY}\n"
        "Client ID:          meho-keycloak\n"
        "Group:              Ops -> MEHO-Operators\n"
        "Group:              Readers -> MEHO-Readers\n"
        "Automatic redirect: on\n"
    )
    await _act(kc, monkeypatch, "off")
    assert (await status()).startswith("Company login:      off\n")

    kc.times_out = lambda method, path: True
    assert await _act(kc, monkeypatch, "status") == host.EXIT_FAILED
    out, err = capfd.readouterr()
    assert out == ""
    assert "cannot tell whether the company login is on" in err


_PROVIDER = "/instances/company"
_FLOW = "/flows/browser/executions"
_ODD_ANSWERS = [
    (_PROVIDER, {}),
    (_PROVIDER, ["x"]),
    (_PROVIDER, None),
    (_PROVIDER, {"config": {}}),
    (_PROVIDER, {"enabled": None, "config": {}}),
    (_PROVIDER, {"enabled": "true", "config": {}}),
    (_PROVIDER, {"enabled": True}),
    (_PROVIDER, {"enabled": True, "config": "x"}),
    ("/mappers", {}),
    ("/mappers", None),
    ("/mappers", ["x"]),
    ("/mappers", [{"id": "1"}]),
    ("/mappers", [{"id": 1, "name": "meho-group-Ops"}]),
    ("/mappers", [{"id": "1", "name": "meho-group-Ops"}]),
    ("/mappers", [{"id": "1", "name": "meho-group-Ops", "config": {}}]),
    ("/admin/realms/meho", {}),
    ("/admin/realms/meho", []),
    (_FLOW, {}),
    (_FLOW, None),
    (_FLOW, ["x"]),
]


@pytest.mark.parametrize("action", ["status", "off"])
@pytest.mark.parametrize(("end", "data"), _ODD_ANSWERS)
async def test_an_odd_answer_of_keycloak_is_never_a_success(
    kc: CompanyKeycloak,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    end: str,
    data: object,
    action: str,
) -> None:
    await _act(kc, monkeypatch, "on", *_OPTIONS)
    kc.person("jane", ["MEHO-Operators"], linked=True)
    capfd.readouterr()
    kc.answers = {("GET", end): Reply(200, data)}

    assert await _act(kc, monkeypatch, action) == host.EXIT_FAILED

    out, err = capfd.readouterr()
    assert err.count("[FAIL]") == 1
    assert "Company login:" not in out
    assert "nobody can log in" not in out
    # The next run does the rest.
    kc.answers = {}
    assert await _act(kc, monkeypatch, "off") == host.EXIT_DONE
    assert kc.users["jane"]["groups"] == []


@pytest.mark.parametrize(
    ("end", "data"),
    [
        ("/groups", {}),
        ("/groups", None),
        ("/groups", [{"name": "MEHO-Operators"}]),
        ("/members", {}),
        ("/members", None),
        ("/members", [{"username": "jane"}]),
        ("/federated-identity", {}),
        ("/federated-identity", [{}]),
        ("/credentials", {}),
        ("/credentials", [{}]),
        ("/authentication/flows", {}),
        ("/authentication/flows", [{}]),
        ("/roles/meho-company-login-company", {}),
        ("/roles/meho-company-login-company/users", {}),
    ],
)
async def test_off_does_not_skip_the_people_on_an_odd_answer(
    kc: CompanyKeycloak,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    end: str,
    data: object,
) -> None:
    await _act(kc, monkeypatch, "on", *_OPTIONS)
    kc.person("jane", ["MEHO-Operators"], linked=True)
    capfd.readouterr()
    kc.answers = {("GET", end): Reply(200, data)}

    assert await _act(kc, monkeypatch, "off") == host.EXIT_FAILED

    out, err = capfd.readouterr()
    assert err.count("[FAIL]") == 1
    assert "nobody can log in" not in out
    assert kc.users["jane"]["groups"] == ["MEHO-Operators"]


async def test_status_needs_the_client_id_and_not_the_discovery_address(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    await _act(kc, monkeypatch, "on", *_OPTIONS)
    del kc.providers["company"]["config"]["metadataDescriptorUrl"]
    assert await _act(kc, monkeypatch, "status") == host.EXIT_DONE
    assert "Discovery address:  not known\n" in capfd.readouterr().out

    del kc.providers["company"]["config"]["clientId"]
    assert await _act(kc, monkeypatch, "status") == host.EXIT_FAILED
    out, err = capfd.readouterr()
    assert out == ""
    assert "Keycloak names no client ID" in err


@pytest.mark.parametrize("data", [{}, None, ["x"]])
async def test_odd_redirect_settings_stop_every_action(
    kc: CompanyKeycloak,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    data: object,
) -> None:
    await _act(kc, monkeypatch, "on", *_OPTIONS)
    await _act(kc, monkeypatch, "redirect", "on")
    capfd.readouterr()
    config_id = kc.redirector["authenticationConfig"]
    kc.answers = {("GET", f"/config/{config_id}"): Reply(200, data)}

    for args in (["status"], ["redirect", "off"], ["off"]):
        assert await _act(kc, monkeypatch, *args) == host.EXIT_FAILED
        out, err = capfd.readouterr()
        assert "cannot read the Identity Provider Redirector settings" in err
        assert "[ok]" not in out
        assert "Automatic redirect" not in out
    assert kc.default_provider() == "company"


@pytest.mark.parametrize("field", ["errorMessage", "error_description"])
@pytest.mark.parametrize(
    ("args", "method", "end"),
    [
        (["on", *_OPTIONS], "GET", "/groups"),
        (["on", *_OPTIONS], "POST", "/import-config"),
        (["on", *_OPTIONS], "POST", "/instances"),
        (["on", *_OPTIONS], "POST", "/mappers"),
        (["redirect", "on"], "POST", "/executions/exec-idp/config"),
        (["off"], "PUT", _PROVIDER),
        (["status"], "GET", _PROVIDER),
    ],
)
async def test_a_secret_that_keycloak_repeats_in_an_error_is_not_printed(
    kc: CompanyKeycloak,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    args: list[str],
    method: str,
    end: str,
    field: str,
) -> None:
    if args[0] != "on":
        await _act(kc, monkeypatch, "on", *_OPTIONS)
    repeated = f"bad request: {_SECRET} and {_ADMIN_SECRET}"
    kc.answers = {(method, end): Reply(400, {field: repeated})}

    assert await _act(kc, monkeypatch, *args) == host.EXIT_FAILED

    out, err = capfd.readouterr()
    assert "HTTP 400" in err
    assert "bad request" not in out + err
    assert _SECRET not in out + err
    assert _ADMIN_SECRET not in out + err


async def test_the_update_job_does_not_print_a_repeated_secret() -> None:
    fake = CompanyKeycloak(bootstrap=None)
    fake.import_realm(_realm_as_imported())
    fake.answers = {("POST", "/instances"): Reply(400, {"errorMessage": f"bad {_SECRET}"})}
    args = host._parser().parse_args(["on", *_WHO, *_OPTIONS])
    plan = _plan(_REALM_FILE, company_login=host._plan(args).model_dump())

    with pytest.raises(RealmStageError, match="HTTP 400") as stopped:
        await finish_realm(plan, {**_ENV, SECRET_ENV: _SECRET}, fake, FakeStore())

    assert _SECRET not in str(stopped.value)


async def test_a_refused_admin_login_changes_nothing(
    kc: CompanyKeycloak, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(_SECRET))
    args = host._parser().parse_args(["on", *_WHO, *_OPTIONS])

    assert await host._run(kc, args, "wrong-admin-secret", "meho-admin") == host.EXIT_FAILED

    assert kc.calls == []
    err = capfd.readouterr().err
    assert "Keycloak refused the login of meho-admin. Nothing was changed." in err
    assert "wrong-admin-secret" not in err


@pytest.mark.parametrize("text", ["", "\n", "two words", "one\ntwo\n"])
async def test_a_bad_client_secret_stops_before_keycloak(
    kc: CompanyKeycloak,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    text: str,
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    args = host._parser().parse_args(["on", *_WHO, *_OPTIONS])
    assert await host._run(kc, args, _ADMIN_SECRET, "meho-admin") == host.EXIT_FAILED
    assert kc.calls == []
    assert "the client secret is empty or holds a space" in capfd.readouterr().err


def test_values_prints_one_key_per_line(capfd: pytest.CaptureFixture[str]) -> None:
    assert host.main(["values", *_OPTIONS, "--group=autoRedirect=true"]) == host.EXIT_DONE
    out = capfd.readouterr().out
    assert json.loads(out)["coreKeycloak"]["companyLogin"]["scopes"] == "openid profile email"
    # meho-host reads and changes exactly this line (company_login_kept_redirect).
    lines = re.findall(r'^      "autoRedirect": (true|false)$', out, re.MULTILINE)
    assert lines == ["false"]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--discovery-url=http://idp.test/x"], "does not start with https://"),
        (["--discovery-url=HTTPS://idp.test/x"], "does not start with https://"),
        (["--discovery-url=https:///x"], "does not start with https://"),
        (["--discovery-url=https://idp.test/a b"], "does not start with https://"),
        (["--discovery-url=https://idp.test:port/x"], "is not a web address"),
        ([f"--discovery-url={_ADDRESS_WITH_PASSWORD}"], "holds a user name"),
        (["--discovery-url= "], "the discovery address is empty"),
        (["--client-id="], "the client ID is empty"),
        (["--groups-claim="], "the groups claim is empty"),
        (["--name= x"], "the name of the login has a space at an end"),
        (["--group=Ops=MEHO-Admins"], "the company group Ops is given twice"),
        (["--group=NoDivider"], "not in the form"),
        (["--group==MEHO-Admins"], "a company group is empty"),
        (["--group=More="], "the MEHO group of the company group More is empty"),
        (["--group=a\nb=MEHO-Admins"], "control character"),
        (["--group=a$(HOME)=MEHO-Admins"], "cannot be kept"),
        (["--group=a$$b=MEHO-Admins"], "cannot be kept"),
        (["--group=a\udcffb=MEHO-Admins"], "cannot be kept"),
    ],
)
def test_a_wrong_option_stops_with_one_line(
    capfd: pytest.CaptureFixture[str], options: list[str], message: str
) -> None:
    assert host.main(["values", *_OPTIONS, *options]) == host.EXIT_FAILED
    printed = capfd.readouterr()
    [line] = printed.err.splitlines()
    assert message in line
    assert "made-up-pass" not in line
    assert not printed.out


def test_no_group_is_refused(capfd: pytest.CaptureFixture[str]) -> None:
    assert host.main(["values", *_OPTIONS[:2]]) == host.EXIT_FAILED
    assert "nobody would get a MEHO group" in capfd.readouterr().err


@pytest.mark.parametrize("args", [[], ["nope"], ["on"], ["redirect"], ["off", "x"]])
def test_a_wrong_command_line_exits_2(capfd: pytest.CaptureFixture[str], args: list[str]) -> None:
    assert host.main(args) == 2


@pytest.fixture
def _no_keycloak_admin(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    for name in ("KEYCLOAK_ADMIN_URL", "KEYCLOAK_ADMIN_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("_no_keycloak_admin")
def test_an_install_without_the_admin_login_fails(capfd: pytest.CaptureFixture[str]) -> None:
    assert host.main(["status"]) == host.EXIT_FAILED
    assert "has no Keycloak admin login for realm meho" in capfd.readouterr().err
