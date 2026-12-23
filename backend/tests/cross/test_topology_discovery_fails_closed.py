# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every topology discovery function is run against each kind of failed read.

The source guard in ``test_topology_populator_and_rule_guards.py`` reads
``except`` blocks. This file checks what the code does: each connector's
``discover_topology`` runs against a stand-in system, and one read at a
time fails in one way: 401, 403, 404 (with and without the vendor's
documented "none found" body), 500, a time-out, a dropped connection, or
an answer that is not valid UTF-8 text. The reads before and after it
answer as a healthy system does.

Allowed results: the function raises, or it names the skipped part with a
reason. Any other result fails the test with the function, the read and
the failure. That is stricter than "not empty": a result that leaves out
one failed read looks complete, too.

A vendor's documented "nothing there" answer is allowed only by an entry
in :data:`_DOCUMENTED_NOTHING_THERE`, with its exact status and body. The
same body with another status is run and is not allowed.

Covered now: connectors that read over HTTP. The others are named in
:data:`_NOT_YET_COVERED` with the kind of stand-in they need.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import httpx
import pytest
import respx

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.hetzner_robot import HetznerRobotConnector
from meho_backplane.connectors.keycloak.connector import KeycloakConnector
from meho_backplane.connectors.keycloak.session import KeycloakClientCredentials
from meho_backplane.connectors.phpipam.connector import PhpipamConnector
from meho_backplane.connectors.phpipam.session import PhpipamCredentials
from meho_backplane.connectors.proxmox.connector import ProxmoxConnector
from meho_backplane.connectors.proxmox.session import ProxmoxCredentials
from meho_backplane.connectors.registry import _eager_import_connectors, all_connectors_v2
from meho_backplane.settings import get_settings

_MADE_UP = "made-up-" + "value"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@dataclass
class _Target:
    name: str = "map-test"
    host: str = "system.example.test"
    port: int | None = 443
    secret_ref: str = "made-up/path"
    auth_model: str | None = "shared_service_account"
    extras: dict[str, Any] = field(
        default_factory=lambda: {"admin_realm": "master", "managed_realm": "meho"}
    )
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    tenant_id: uuid.UUID = field(default_factory=uuid.uuid4)


def _operator() -> Operator:
    return Operator(
        sub="op-topology",
        raw_jwt="op.topology.jwt",
        tenant_id=uuid.uuid4(),
        tenant_role=TenantRole.OPERATOR,
        in_code_kind="person",
    )


class _Failure(NamedTuple):
    """One way a read fails."""

    name: str
    status: int | None = None
    none_found_body: bool = False
    error: type[Exception] | None = None


_FAILURES = (
    _Failure("401", 401),
    _Failure("403", 403),
    _Failure("404", 404),
    _Failure("500", 500),
    _Failure("501", 501),
    _Failure("time-out", error=httpx.ReadTimeout),
    _Failure("dropped connection", error=httpx.RemoteProtocolError),
    _Failure("not UTF-8 text", 200),
)
#: The vendor's "none found" body, sent with every status, not only 404.
_NONE_FOUND_FAILURES = tuple(
    _Failure(f"{status} with the none-found body", status, none_found_body=True)
    for status in (401, 403, 404, 500, 501)
)


class _Read(NamedTuple):
    """One request of a discovery run and its healthy answer."""

    method: str
    path: str
    answer: Any
    none_found_body: Any = None


class _HttpCase(NamedTuple):
    connector: str
    function: str
    reads: tuple[_Read, ...]
    run: Callable[[], Awaitable[Any]]


class _NothingThere(NamedTuple):
    """A vendor's documented "nothing there" answer: exact status and body."""

    connector: str
    function: str
    request: str
    status: int
    body: str


def _body(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


_ROBOT_NO_SERVERS = {"error": {"status": 404, "code": "SERVER_NOT_FOUND", "message": "none"}}
_ROBOT_NO_SUBNETS = {"error": {"status": 404, "code": "NOT_FOUND", "message": "none"}}
_PHPIPAM_NO_ADDRESSES = {"code": 404, "success": False, "message": "No addresses found"}

#: Documented "nothing there" answers a discovery function may read as empty.
_DOCUMENTED_NOTHING_THERE: dict[_NothingThere, str] = {
    _NothingThere(
        "hetzner_robot", "discover_robot_topology", "GET /server", 404, _body(_ROBOT_NO_SERVERS)
    ): "the Robot reference answers 404 SERVER_NOT_FOUND for an account with no servers",
    _NothingThere(
        "hetzner_robot", "discover_robot_topology", "GET /subnet", 404, _body(_ROBOT_NO_SUBNETS)
    ): "the Robot reference answers 404 NOT_FOUND for an account with no subnets",
    _NothingThere(
        "phpipam",
        "PhpipamConnector.discover_topology",
        "GET /api/meho/subnets/7/addresses/",
        404,
        _body(_PHPIPAM_NO_ADDRESSES),
    ): "the phpIPAM API answers 404 'No addresses found' for a subnet with no used addresses",
}

#: Connectors with a discovery function this file does not run yet, and why.
_NOT_YET_COVERED: dict[str, str] = {
    "bind9": "reads over SSH; needs an SSH stand-in",
    "pfsense": "reads over SSH; needs an SSH stand-in",
    "windows_dns": "reads over PowerShell remoting; needs a PowerShell stand-in",
    "kubernetes": "reads with the Kubernetes SDK client; needs an SDK stand-in",
}


def _keycloak() -> _HttpCase:
    async def _loader(_target: Any, _operator: Operator) -> KeycloakClientCredentials:
        return KeycloakClientCredentials(client_id="meho-admin", client_secret=_MADE_UP)

    async def _run() -> Any:
        connector = KeycloakConnector(credentials_loader=_loader)
        try:
            return await connector.discover_topology(_Target(), operator=_operator())
        finally:
            await connector.aclose()

    reads = (
        _Read(
            "POST",
            "/realms/master/protocol/openid-connect/token",
            {"access_token": "kc-tok", "expires_in": 300},
        ),
        _Read("GET", "/admin/realms/meho", {"realm": "meho", "enabled": True}),
        _Read(
            "GET",
            "/admin/realms/meho/identity-provider/instances",
            [{"alias": "entra-oidc", "providerId": "oidc", "enabled": True}],
        ),
    )
    return _HttpCase("keycloak", "KeycloakConnector.discover_topology", reads, _run)


def _proxmox() -> _HttpCase:
    async def _loader(_target: Any, _operator: Operator) -> ProxmoxCredentials:
        return ProxmoxCredentials(mode="token", token_id="reader@pve!map", token_secret=_MADE_UP)

    async def _run() -> Any:
        connector = ProxmoxConnector(credentials_loader=_loader)
        try:
            return await connector.discover_topology(_Target(), operator=_operator())
        finally:
            await connector.aclose()

    resources = {"data": [{"type": "node", "node": "pve01", "status": "online"}]}
    reads = (_Read("GET", "/api2/json/cluster/resources", resources),)
    return _HttpCase("proxmox", "ProxmoxConnector.discover_topology", reads, _run)


def _hetzner_robot() -> _HttpCase:
    async def _loader(_target: Any, _operator: Operator) -> dict[str, str]:
        return {"username": "made-up-user", "password": _MADE_UP}

    async def _run() -> Any:
        connector = HetznerRobotConnector(credentials_loader=_loader)
        try:
            return await connector.discover_topology(_Target(), operator=_operator())
        finally:
            await connector.aclose()

    server = {"server": {"server_ip": "192.0.2.10", "server_number": 321, "server_name": "web"}}
    subnet = {"subnet": {"ip": "198.51.100.0", "mask": 29, "server_number": 321}}
    vswitch = {"id": 4321, "name": "lan", "vlan": 4000, "cancelled": False}
    reads = (
        _Read("GET", "/server", [server], _ROBOT_NO_SERVERS),
        _Read("GET", "/subnet", [subnet], _ROBOT_NO_SUBNETS),
        _Read("GET", "/vswitch", [vswitch]),
        _Read("GET", "/vswitch/4321", {**vswitch, "server": [], "subnet": []}),
    )
    return _HttpCase("hetzner_robot", "discover_robot_topology", reads, _run)


def _phpipam() -> _HttpCase:
    async def _loader(_target: Any, _operator: Operator) -> PhpipamCredentials:
        return PhpipamCredentials(username="reader", password=_MADE_UP)

    async def _run() -> Any:
        connector = PhpipamConnector(credentials_loader=_loader)
        try:
            return await connector.discover_topology(
                _Target(extras={"app_id": "meho"}), operator=_operator()
            )
        finally:
            await connector.aclose()

    subnets = {
        "code": 200,
        "success": True,
        "data": [
            {
                "id": "7",
                "subnet": "192.0.2.0",
                "mask": "24",
                "sectionId": "1",
                "isFolder": "0",
                "isFull": "0",
                "isPool": "0",
            }
        ],
    }
    addresses = {
        "code": 200,
        "success": True,
        "data": [
            {
                "id": "1",
                "ip": "192.0.2.10",
                "hostname": "web.example.test",
                "mac": "aa:bb:cc:dd:ee:ff",
            }
        ],
    }
    reads = (
        _Read("POST", "/api/meho/user/", {"code": 200, "success": True, "data": {"token": "tok"}}),
        _Read("GET", "/api/meho/subnets/", subnets),
        _Read("GET", "/api/meho/subnets/7/addresses/", addresses, _PHPIPAM_NO_ADDRESSES),
    )
    return _HttpCase("phpipam", "PhpipamConnector.discover_topology", reads, _run)


_HTTP_CASES = (_keycloak, _proxmox, _hetzner_robot, _phpipam)


def _failed_answer(read: _Read, failure: _Failure) -> tuple[Any, str]:
    """Return the respx side effect of *failure* on *read*, and the body text it sends."""
    if failure.error is not None:
        return failure.error(f"stand-in {failure.name}"), ""
    if failure.status == 200:
        bad = b'{"data": "\xff\xfe\x80"}'
        return httpx.Response(200, content=bad, headers={"content-type": "application/json"}), ""
    body = _body(read.none_found_body if failure.none_found_body else {"error": "failed"})
    response = httpx.Response(
        failure.status or 500, content=body.encode(), headers={"content-type": "application/json"}
    )
    return response, body


def _reports_a_skip(result: Any) -> bool:
    """Return ``True`` when *result* names a skipped part with a non-blank reason."""
    for node in getattr(result, "nodes", ()):
        skipped = node.properties.get("zones_skipped")
        if skipped and all(
            isinstance(s, Mapping)
            and isinstance(s.get("reason"), str)
            and bool(s["reason"].strip())
            for s in skipped
        ):
            return True
    return False


async def _finding(
    case: _HttpCase,
    failed: int,
    failure: _Failure,
    allowed: Mapping[_NothingThere, str],
) -> str | None:
    """Run *case* with read number *failed* failing; return what is wrong, or ``None``."""
    read = case.reads[failed]
    request = f"{read.method} {read.path}"
    async with respx.mock(assert_all_called=False) as router:
        for other in case.reads:
            if other is not read:
                router.route(method=other.method, path=other.path).respond(200, json=other.answer)
        failed_route = router.route(method=read.method, path=read.path)
        failed_route.side_effect, body = _failed_answer(read, failure)
        try:
            result = await case.run()
        except AssertionError:
            # Never swallow respx AllMockedAssertionError (e.g. unmocked fallback URL)
            # or real assertion failures as "failed closed".
            raise
        except Exception:
            # A raise before the failed read would prove nothing.
            assert failed_route.called, f"{case.function} stopped before {request}"
            return None
    assert failed_route.called, f"{case.function} never reached {request}"
    if _reports_a_skip(result):
        return None
    if _NothingThere(case.connector, case.function, request, failure.status or 0, body) in allowed:
        return None
    return f"{case.function}: {failure.name} on {request} gave a result with no skip and no error"


def _matrix(case: _HttpCase) -> Iterator[tuple[int, _Failure]]:
    for index, read in enumerate(case.reads):
        yield from ((index, f) for f in _FAILURES)
        if read.none_found_body is not None:
            yield from ((index, f) for f in _NONE_FOUND_FAILURES)


@pytest.mark.parametrize(
    ("make_case", "failed", "failure"),
    [
        pytest.param(make, i, f, id=f"{make.__name__}-{make().reads[i].path}-{f.name}")
        for make in _HTTP_CASES
        for i, f in _matrix(make())
    ],
)
async def test_http_discovery_fails_closed(
    make_case: Callable[[], _HttpCase], failed: int, failure: _Failure
) -> None:
    finding = await _finding(make_case(), failed, failure, _DOCUMENTED_NOTHING_THERE)
    assert finding is None, finding


@pytest.mark.parametrize("make_case", _HTTP_CASES)
async def test_http_stand_in_answers_as_a_healthy_system(
    make_case: Callable[[], _HttpCase],
) -> None:
    """With no failed read, each discovery run makes every read and returns a map."""
    case = make_case()
    async with respx.mock(assert_all_called=True) as router:
        for read in case.reads:
            router.route(method=read.method, path=read.path).respond(200, json=read.answer)
        result = await case.run()
    assert len(result.nodes) > 1


async def test_every_documented_nothing_there_answer_is_read_as_empty() -> None:
    """Each allow entry matches a real read that returns a result for exactly that answer."""
    cases = {case.connector: case for case in (make() for make in _HTTP_CASES)}
    for entry in _DOCUMENTED_NOTHING_THERE:
        case = cases[entry.connector]
        assert entry.function == case.function, entry
        index = [f"{r.method} {r.path}" for r in case.reads].index(entry.request)
        assert _body(case.reads[index].none_found_body) == entry.body, entry
        failure = _Failure("documented none found", entry.status, none_found_body=True)
        assert await _finding(case, index, failure, {}) is not None, entry


def test_every_discovery_connector_is_covered_or_named() -> None:
    """A new ``discover_topology`` gets a stand-in here or a named entry with its reason."""
    _eager_import_connectors()
    with_discovery = {
        cls.__module__.split(".")[2]
        for cls in all_connectors_v2().values()
        if getattr(cls, "discover_topology", None) is not Connector.discover_topology
    }
    covered = {make().connector for make in _HTTP_CASES}
    assert covered.isdisjoint(_NOT_YET_COVERED)
    assert with_discovery == covered | set(_NOT_YET_COVERED)


# Made-up discovery functions: the four shapes a source reader got wrong.

_MADE_UP_NONE_FOUND = {"error": {"code": "NOT_FOUND"}}
_MADE_UP_ALLOWED = {
    _NothingThere("made_up", "discover", "GET /networks", 404, _body(_MADE_UP_NONE_FOUND)): (
        "the made-up vendor documents a 404 NOT_FOUND for no networks"
    )
}
_Discover = Callable[[Callable[[str], Awaitable[Any]]], Awaitable[list[Any]]]


async def _raises_but_not_for_401(get_json: Callable[[str], Awaitable[Any]]) -> list[Any]:
    try:
        return list(await get_json("/hosts")) + list(await get_json("/networks"))
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (403, 404, 501):
            raise
        return []


async def _none_found_ignores_status(get_json: Callable[[str], Awaitable[Any]]) -> list[Any]:
    hosts = list(await get_json("/hosts"))
    try:
        return hosts + list(await get_json("/networks"))
    except httpx.HTTPStatusError as exc:
        if exc.response.json().get("error", {}).get("code") == "NOT_FOUND":
            return hosts
        raise


async def _second_handler_swallows(get_json: Callable[[str], Awaitable[Any]]) -> list[Any]:
    try:
        hosts = list(await get_json("/hosts"))
    except httpx.HTTPStatusError:
        raise
    try:
        networks = list(await get_json("/networks"))
    except httpx.HTTPStatusError:
        networks = []
    return hosts + networks


async def _nested_helper_returns_empty(get_json: Callable[[str], Awaitable[Any]]) -> list[Any]:
    def _rows(payload: Any) -> list[Any]:
        if not payload:
            return []
        return list(payload)

    try:
        return _rows(await get_json("/hosts")) + _rows(await get_json("/networks"))
    except httpx.HTTPStatusError as exc:
        raise RuntimeError("the read failed") from exc


def _made_up_case(discover: _Discover) -> _HttpCase:
    async def _run() -> Any:
        async with httpx.AsyncClient(base_url="https://made-up.example.test") as client:

            async def get_json(path: str) -> Any:
                response = await client.get(path)
                response.raise_for_status()
                return response.json()

            return await discover(get_json)

    reads = (
        _Read("GET", "/hosts", [{"name": "web"}]),
        _Read("GET", "/networks", [{"name": "lan"}], _MADE_UP_NONE_FOUND),
    )
    return _HttpCase("made_up", "discover", reads, _run)


async def _made_up_findings(discover: _Discover) -> list[str]:
    case = _made_up_case(discover)
    findings = [await _finding(case, i, f, _MADE_UP_ALLOWED) for i, f in _matrix(case)]
    return [f for f in findings if f is not None]


async def test_catches_a_handler_that_raises_for_403_404_501_but_not_401() -> None:
    findings = await _made_up_findings(_raises_but_not_for_401)
    assert "discover: 401 on GET /hosts gave a result with no skip and no error" in findings


async def test_catches_a_none_found_check_that_ignores_the_status() -> None:
    findings = await _made_up_findings(_none_found_ignores_status)
    assert findings == [
        f"discover: {status} with the none-found body on GET /networks gave a result "
        "with no skip and no error"
        for status in (401, 403, 500, 501)
    ]


async def test_catches_the_second_of_two_handlers_of_the_same_kind() -> None:
    findings = await _made_up_findings(_second_handler_swallows)
    assert findings
    assert all("on GET /networks" in f for f in findings)


async def test_a_nested_helper_that_returns_empty_is_no_false_alarm() -> None:
    assert await _made_up_findings(_nested_helper_returns_empty) == []


async def test_unmocked_fallback_url_does_not_pass_as_failed_closed() -> None:
    """Swallowing a failed read and falling back to an unmocked URL raises AssertionError."""

    async def _falls_back_to_unmocked(get_json: Callable[[str], Awaitable[Any]]) -> list[Any]:
        try:
            return list(await get_json("/hosts"))
        except httpx.HTTPStatusError:
            return list(await get_json("/unmocked-fallback"))

    case = _made_up_case(_falls_back_to_unmocked)
    with pytest.raises(AssertionError):
        await _finding(case, 0, _Failure("501", 501), _MADE_UP_ALLOWED)
