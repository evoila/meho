# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the Azure VMware Solution, SQL and AKS assessments of Azure Migrate.

Azure Resource Manager and Microsoft's login service are mocked with respx.
The answers have the shape of Microsoft's own API examples; all names, ids
and numbers are made up. The tests run the real connector, the real retry
rules and, for stored results, the real dispatcher and reducer.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from meho_backplane.connectors.azure import (
    AZURE_CONNECTOR_ID,
    AZURE_IMPL_ID,
    AZURE_PRODUCT,
    AZURE_VERSION,
    AzureConnector,
    _http,
    _polling,
    migrate_writes,
    register_azure_typed_operations,
)
from meho_backplane.connectors.azure._errors import (
    AzureConflictError,
    AzureForbiddenError,
    AzureNotFoundError,
    AzureRequestError,
    AzureServerError,
)
from meho_backplane.connectors.azure.migrate import OPS, WHEN_TO_USE, MigrateOps
from meho_backplane.connectors.azure.migrate_assessment_ops import ASSESSMENT_OPS
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.result_handle_store import ResultHandleStore
from meho_backplane.operations import dispatch, reset_dispatcher_caches, set_default_reducer
from meho_backplane.operations._handler_resolve import (
    get_or_create_connector_instance,
    reset_handler_cache,
)
from meho_backplane.operations._validate import validate_params
from meho_backplane.operations.jsonflux_reducer import JsonFluxReducer
from meho_backplane.settings import get_settings
from tests.connectors.azure._azure_fixtures import (
    ARM_BASE,
    ARM_HOST,
    SUBSCRIPTION_A,
    SUBSCRIPTION_B,
    AzureTargetStub,
    CountingLoader,
    login_token,
    operator,
    token_answer,
    token_url,
)

RG = "rg-migrate-example"
PROJECT = "example-assessment-project"
GROUP = "example-group"
NAME = "example-assessment"
#: Made up. It must never leave MEHO.
MADE_UP_SECRET = "made-up-password-for-tests"

KINDS = ("avs", "sql", "aks")


def _project_path(subscription: str = SUBSCRIPTION_A) -> str:
    return (
        f"/subscriptions/{subscription}/resourceGroups/{RG}"
        f"/providers/Microsoft.Migrate/assessmentProjects/{PROJECT}"
    )


def _group_path(subscription: str = SUBSCRIPTION_A) -> str:
    return f"{_project_path(subscription)}/groups/{GROUP}"


def _path(kind: str, subscription: str = SUBSCRIPTION_A) -> str:
    """The resource ID of the assessment *kind* makes."""
    if kind == "aks":
        return f"{_project_path(subscription)}/aksAssessments/{NAME}"
    return f"{_group_path(subscription)}/{kind}Assessments/{NAME}"


#: The list of rows each kind reads.
ROWS_PART = {"avs": "avsAssessedMachines", "sql": "assessedSqlInstances", "aks": "assessedWebApps"}
#: The name of that list in an omission.
ROWS_NAME = {"avs": "machines", "sql": "SQL instances", "aks": "web apps"}

_COMMON: dict[str, Any] = {
    "resource_group": RG,
    "project": PROJECT,
    "group": GROUP,
    "assessment": NAME,
    "region": "westeurope",
    "sizing": "performance",
}
CREATE: dict[str, dict[str, Any]] = {
    "avs": {**_COMMON, "node_types": ["AV36P", "AV64"]},
    "sql": dict(_COMMON),
    "aks": dict(_COMMON),
}
SHOW: dict[str, dict[str, Any]] = {
    kind: {"resource_group": RG, "project": PROJECT, "assessment": NAME}
    | ({} if kind == "aks" else {"group": GROUP})
    for kind in KINDS
}

#: What MEHO sends for the calls in CREATE.
BODY: dict[str, dict[str, Any]] = {
    "avs": {
        "azureLocation": "westeurope",
        "currency": "EUR",
        "sizingCriterion": "PerformanceBased",
        "reservedInstance": "None",
        "scalingFactor": 1.0,
        "azureOfferCode": "MSAZR0003P",
        "percentile": "Percentile95",
        "timeRange": "Day",
        "nodeTypes": ["AV36P", "AV64"],
        "failuresToTolerateAndRaidLevelList": ["Ftt1Raid1", "Ftt2Raid6"],
        "vcpuOversubscription": 4.0,
    },
    "sql": {
        "azureLocation": "westeurope",
        "currency": "EUR",
        "sizingCriterion": "PerformanceBased",
        "reservedInstance": "None",
        "reservedInstanceForVm": "None",
        "scalingFactor": 1.0,
        "azureOfferCode": "MSAZR0003P",
        "azureOfferCodeForVm": "MSAZR0003P",
        "percentile": "Percentile95",
        "timeRange": "Day",
        "osLicense": "No",
        "sqlServerLicense": "No",
        "environmentType": "Production",
        "optimizationLogic": "MinimizeCost",
    },
    "aks": {
        "scope": {"serverGroupId": _group_path()},
        "settings": {
            "azureLocation": "westeurope",
            "currency": "EUR",
            "sizingCriteria": "PerformanceBased",
            "savingsOptions": "None",
            "scalingFactor": 1.0,
            "environmentType": "Production",
            "licensingProgram": "Default",
            "category": "All",
            "consolidation": "Full",
            "pricingTier": "Standard",
            "performanceData": {"timeRange": "Day", "percentile": "Percentile95"},
        },
    },
}

#: What Azure adds when it has computed an assessment.
_COMPUTED: dict[str, dict[str, Any]] = {
    "avs": {
        "numberOfMachines": 2,
        "suitability": "Suitable",
        "suitabilityExplanation": "NotApplicable",
        "suitabilitySummary": {"suitable": 1, "conditionallySuitable": 1},
        "numberOfNodes": 3,
        "avsEstimatedNodes": [
            {
                "nodeType": "AV36P",
                "nodeNumber": 3,
                "fttRaidLevel": "Ftt1Raid1",
                "monthlyPrice": 9088.5,
            }
        ],
        "limitingFactor": "Storage",
        "cpuUtilization": 46.3,
        "ramUtilization": 12.7,
        "storageUtilization": 77.4,
        "totalMonthlyCost": 9208.5,
        "costComponents": [
            {"name": "MonthlyAvsNodeCost", "value": 9088.5},
            {"name": "MonthlyAvsNetworkCost", "value": 120},
        ],
        "isVcfByolEnabled": True,
        "confidenceRatingInPercentage": 100.0,
    },
    "sql": {"confidenceRatingInPercentage": 80.0},
    "aks": {
        "webAppCount": 2,
        "webServerCount": 1,
        "machineCount": 1,
        "totalMonthlyCost": 310.5,
    },
}


def _assessment(
    kind: str, status: str = "Completed", subscription: str = SUBSCRIPTION_A, **over: Any
) -> dict[str, Any]:
    """Azure's answer for one assessment made with the calls in CREATE."""
    result = {"status": status, "updatedTimestamp": "2026-09-26T13:36:01Z", **_COMPUTED[kind]}
    if kind == "aks":
        props = {
            "scope": {"serverGroupId": _group_path(subscription)},
            "settings": {**BODY["aks"]["settings"], **over},
            "details": result,
        }
    else:
        props = {**BODY[kind], **result, **over}
    return {"name": NAME, "id": _path(kind, subscription), "properties": props}


def _machine(number: int) -> dict[str, Any]:
    return {
        "name": f"assessed-{number}",
        "properties": {
            "displayName": f"example-vm-{number:02d}",
            "datacenterMachineArmId": (
                f"/subscriptions/{SUBSCRIPTION_A}/resourceGroups/{RG}/providers/Microsoft.OffAzure"
                f"/vmwareSites/example-site/machines/m-{number}"
            ),
            "suitability": "Suitable",
            "suitabilityExplanation": "NotApplicable",
            "numberOfCores": 8,
            "megabytesOfMemory": 32768.0,
            "storageInUseGB": 80.5,
        },
    }


def _instance(number: int) -> dict[str, Any]:
    return {
        "name": f"instance-{number}",
        "properties": {
            "instanceName": "MSSQLSERVER",
            "machineName": f"example-sql-{number:02d}",
            "sqlEdition": "Standard Edition (64-bit)",
            "sqlVersion": "SQL Server 2019",
            "numberOfCoresAllocated": 4,
            "databaseSummary": {"numberOfUserDatabases": 5},
            "recommendedAzureSqlTargetType": "AzureSqlManagedInstance",
            "recommendedSuitability": "SuitableForSqlMI",
            "azureSqlMISuitabilityDetails": {"monthlyComputeCost": 200.5, "monthlyStorageCost": 9},
            "azureSqlVMSuitabilityDetails": {"monthlyComputeCost": 1, "monthlyStorageCost": 2},
        },
    }


def _web_app(number: int) -> dict[str, Any]:
    return {
        "name": f"app-{number}",
        "properties": {
            "displayName": f"example-app-{number:02d}",
            "webAppType": "IIS",
            "webServerDisplayName": "example-iis",
            "machineDisplayName": "example-web-01",
            "suitabilityResult": {
                "readiness": "ReadyWithConditions",
                "failedChecks": [{"name": "OldFramework", "description": "Example."}],
            },
            "recommendationResult": {
                "clusterName": "example-cluster",
                "nodePoolName": "linuxpool",
                "nodePoolArmSkuName": "Standard_D4s_v5",
                "approxMonthlyCost": 3,
            },
        },
    }


ROW = {"avs": _machine, "sql": _instance, "aks": _web_app}

SUMMARY: dict[str, dict[str, Any]] = {
    "sql": {
        "numberOfMachines": 2,
        "numberOfSqlInstances": 2,
        "numberOfSqlDatabases": 10,
        "assessmentSummary": {
            "azureSqlManagedInstance": {
                "suitabilitySummary": {"suitableForSqlMI": 2},
                "monthlyComputeCost": 401,
                "monthlyStorageCost": 18,
                "monthlyLicenseCost": 60,
                "monthlySecurityCost": 0.0,
            },
            "recommended": {
                "suitabilitySummary": {"suitableForSqlMI": 2},
                "monthlyComputeCost": 401,
                "monthlyStorageCost": 18,
                "monthlyLicenseCost": 60,
                "monthlySecurityCost": 0.0,
            },
        },
    },
    "aks": {
        "aksAssessmentSummary": {
            "webAppCount": 2,
            "webServerCount": 1,
            "machineCount": 1,
            "totalMonthlyCost": 310.5,
        },
        "suitabilityPerTarget": {"AKS": {"Ready": 1, "ReadyWithConditions": 1}},
        "monthlyComputeCost": 290.5,
        "monthlyStorageCost": 20,
    },
}
CLUSTER = {
    "name": "example-cluster",
    "properties": {
        "name": "example-cluster",
        "region": "westeurope",
        "podCount": 2,
        "monthlyCost": 310.5,
        "nodePools": [
            {
                "name": "linuxpool",
                "mode": "User",
                "osType": "Linux",
                "armSkuName": "Standard_D4s_v5",
                "nodeCount": 2,
                "monthlyCost": 290.5,
            }
        ],
    },
}


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Polls do not sleep, and the clock moves 5 s per read."""
    clock = iter(range(0, 1_000_000, 5))
    monkeypatch.setattr(migrate_writes, "_monotonic", lambda: float(next(clock)))
    for module in (migrate_writes, _polling, _http):
        monkeypatch.setattr(module, "_sleep", AsyncMock())


@pytest.fixture(autouse=True)
def _locks(monkeypatch: pytest.MonkeyPatch) -> dict[int, asyncio.Lock]:
    """The PostgreSQL lock of an assessment, as one ``asyncio.Lock`` per key."""
    locks: dict[int, asyncio.Lock] = {}

    @asynccontextmanager
    async def fake(key: int, **_: Any) -> AsyncIterator[bool]:
        async with locks.setdefault(key, asyncio.Lock()):
            yield True

    monkeypatch.setattr(migrate_writes, "advisory_lock", fake)
    return locks


def _op(kind: str, verb: str) -> Any:
    return next(op for op in OPS if op.op_id == f"azure.migrate.{kind}_assessment.{verb}")


async def _run(
    kind: str, verb: str, params: dict[str, Any] | None = None, target: Any = None
) -> dict[str, Any]:
    """Call the operation's method on a real connector."""
    connector = AzureConnector(credentials_loader=CountingLoader())
    handler = getattr(connector, _op(kind, verb).handler_attr)
    default = CREATE if verb == "create" else SHOW
    result: dict[str, Any] = await handler(
        operator(), target or AzureTargetStub(), default[kind] if params is None else params
    )
    return result


def _login(mock: respx.MockRouter) -> respx.Route:
    return mock.post(token_url()).respond(200, json=token_answer(login_token()))


def _arm(mock: respx.MockRouter, method: str, path: str) -> respx.Route:
    return mock.route(method=method, host=ARM_HOST, path=path)


def _error(status: int, code: str = "Example", message: str = "Example.") -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": message}})


def _ok(body: Any) -> httpx.Response:
    return httpx.Response(200, json=body)


def _list(*items: Any, next_link: str | None = None) -> httpx.Response:
    return _ok({"value": list(items), "nextLink": next_link})


def _parts(kind: str) -> dict[str, httpx.Response]:
    """The good answer of every result list of *kind*, by its path part."""
    parts = {ROWS_PART[kind]: _list(ROW[kind](1), ROW[kind](2))}
    if kind in SUMMARY:
        parts["summaries"] = _list({"name": "default", "properties": SUMMARY[kind]})
    if kind == "aks":
        parts["clusters"] = _list(CLUSTER)
    return parts


def _show_routes(
    mock: respx.MockRouter,
    kind: str,
    assessment: Any = None,
    **changed: httpx.Response,
) -> dict[str, respx.Route]:
    """Mock a computed assessment and its lists; *changed* replaces single answers."""
    _login(mock)
    _arm(mock, "GET", _path(kind)).mock(
        return_value=_ok(_assessment(kind) if assessment is None else assessment)
    )
    return {
        part: _arm(mock, "GET", f"{_path(kind)}/{part}").mock(return_value=answer)
        for part, answer in {**_parts(kind), **changed}.items()
    }


def _reasons(result: dict[str, Any]) -> list[tuple[str, str]]:
    assert result["omissions"]["count"] == len(result["omissions"]["items"])
    return [(item["what"], item["reason"]) for item in result["omissions"]["items"]]


# ----------------------------------------------------------------------
# Creates
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_create_puts_the_settings_and_follows_the_computation(kind: str) -> None:
    with respx.mock() as mock:
        _login(mock)
        get = _arm(mock, "GET", _path(kind)).mock(
            side_effect=[
                _error(404),
                _ok(_assessment(kind, "Running")),
                _ok(_assessment(kind)),
            ]
        )
        put = _arm(mock, "PUT", _path(kind)).respond(201, json=_assessment(kind, "Created"))
        result = await _run(kind, "create")

    assert json.loads(put.calls.last.request.content) == {"properties": BODY[kind]}
    assert put.calls.last.request.url.params["api-version"] == "2024-01-15"
    assert get.call_count == 3
    assert (result["state"], result["done"], result["failed"]) == ("created", True, False)
    assert result["status"] == "Completed"
    assert result["poll_error"] is None
    assert result["assessment"]["region"] == "westeurope"


@pytest.mark.asyncio
async def test_the_caller_s_choices_reach_azure_in_the_words_of_each_kind() -> None:
    choices = {"pricing": "reserved_3_year", "currency": "USD", "comfort_factor": 1.3}
    sent = {}
    for kind in KINDS:
        params = {**CREATE[kind], **choices, "sizing": "as_on_premises"}
        if kind == "sql":
            params["hybrid_benefit"] = True
        with respx.mock() as mock:
            _login(mock)
            _arm(mock, "GET", _path(kind)).mock(side_effect=[_error(404), _ok(_assessment(kind))])
            put = _arm(mock, "PUT", _path(kind)).respond(201, json={})
            await _run(kind, "create", params)
        sent[kind] = json.loads(put.calls.last.request.content)["properties"]

    settings = {"avs": sent["avs"], "sql": sent["sql"], "aks": sent["aks"]["settings"]}
    for kind in KINDS:
        assert settings[kind]["currency"] == "USD"
        assert settings[kind]["scalingFactor"] == 1.3
    assert settings["avs"]["reservedInstance"] == "RI3Year"
    assert settings["sql"]["reservedInstance"] == "RI3Year"
    assert settings["sql"]["reservedInstanceForVm"] == "RI3Year"
    assert settings["sql"]["osLicense"] == settings["sql"]["sqlServerLicense"] == "Yes"
    assert settings["aks"]["savingsOptions"] == "ThreeYearsReserved"
    assert settings["aks"]["sizingCriteria"] == "AsOnPremises"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_repeated_create_sends_no_second_put(kind: str) -> None:
    """Azure may write the same settings with other letter case or in another order."""
    existing = _assessment(
        kind,
        azureLocation="WestEurope",
        **({"nodeTypes": ["AV64", "AV36P"]} if kind == "avs" else {}),
    )
    with respx.mock(assert_all_called=False) as mock:
        _login(mock)
        _arm(mock, "GET", _path(kind)).respond(200, json=existing)
        put = _arm(mock, "PUT", _path(kind)).respond(200, json={})
        result = await _run(kind, "create")

    assert not put.called
    assert (result["state"], result["done"]) == ("existing", True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "over", "named"),
    [
        ("avs", {"nodeTypes": ["AV36P"]}, "node_types"),
        ("avs", {"nodeTypes": None}, "node_types"),
        ("avs", {"azureLocation": "northeurope", "currency": "USD"}, "region, currency"),
        ("avs", {"vcpuOversubscription": 2.0}, "vcpuOversubscription"),
        ("sql", {"osLicense": "Yes", "sqlServerLicense": "Yes"}, "hybrid_benefit"),
        ("sql", {"reservedInstanceForVm": "RI1Year"}, "pricing"),
        ("aks", {"savingsOptions": "OneYearReserved"}, "pricing"),
        ("aks", {"scalingFactor": 1.5}, "comfort_factor"),
        ("aks", {"performanceData": None}, "timeRange, percentile"),
    ],
)
async def test_an_assessment_with_other_settings_is_refused_and_not_changed(
    kind: str, over: dict[str, Any], named: str
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        _login(mock)
        _arm(mock, "GET", _path(kind)).respond(200, json=_assessment(kind, **over))
        put = _arm(mock, "PUT", _path(kind)).respond(200, json={})
        with pytest.raises(ValueError, match=rf"other settings \({named}\)"):
            await _run(kind, "create")

    assert not put.called


@pytest.mark.asyncio
async def test_an_aks_assessment_of_another_group_is_refused() -> None:
    """AKS names belong to the project, so the same name can be about another group."""
    existing = _assessment("aks")
    existing["properties"]["scope"]["serverGroupId"] = f"{_project_path()}/groups/other-group"
    with respx.mock(assert_all_called=False) as mock:
        _login(mock)
        _arm(mock, "GET", _path("aks")).respond(200, json=existing)
        put = _arm(mock, "PUT", _path("aks")).respond(200, json={})
        with pytest.raises(ValueError, match=r"other settings \(group\)"):
            await _run("aks", "create")

    assert not put.called


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("status", "done", "failed"),
    [("OutOfSync", True, False), ("Invalid", False, True), ("Running", False, False)],
)
async def test_a_create_says_done_only_when_azure_computed_it(
    kind: str, status: str, done: bool, failed: bool
) -> None:
    with respx.mock() as mock:
        _login(mock)
        answers = iter([_error(404)])
        _arm(mock, "GET", _path(kind)).mock(
            side_effect=lambda _: next(answers, _ok(_assessment(kind, status)))
        )
        _arm(mock, "PUT", _path(kind)).respond(201, json={})
        result = await _run(kind, "create")

    assert (result["done"], result["failed"], result["status"]) == (done, failed, status)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_read_after_the_put_is_named_with_the_right_operation(kind: str) -> None:
    with respx.mock() as mock:
        _login(mock)
        answers = iter([_error(404)])
        _arm(mock, "GET", _path(kind)).mock(side_effect=lambda _: next(answers, _error(500)))
        put = _arm(mock, "PUT", _path(kind)).respond(201, json={})
        result = await _run(kind, "create")

    assert put.call_count == 1
    assert (result["state"], result["done"], result["assessment"]) == ("created", False, None)
    assert f"azure.migrate.{kind}_assessment.show" in result["poll_error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("answer", [_error(403, "AuthorizationFailed"), _error(500)])
async def test_a_failed_check_before_the_put_sends_no_put(
    kind: str, answer: httpx.Response
) -> None:
    """Only a 404 means that the assessment is missing."""
    with respx.mock(assert_all_called=False) as mock:
        _login(mock)
        _arm(mock, "GET", _path(kind)).mock(return_value=answer)
        put = _arm(mock, "PUT", _path(kind)).respond(201, json={})
        with pytest.raises((AzureForbiddenError, AzureServerError)):
            await _run(kind, "create")

    assert not put.called


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_refused_put_keeps_azures_code_and_hides_a_secret(kind: str) -> None:
    with respx.mock() as mock:
        _login(mock)
        _arm(mock, "GET", _path(kind)).mock(return_value=_error(404))
        _arm(mock, "PUT", _path(kind)).mock(
            return_value=_error(400, "NoData", f"No data. password={MADE_UP_SECRET}")
        )
        with pytest.raises(AzureRequestError) as caught:
            await _run(kind, "create")

    assert caught.value.azure_error_code == "NoData"
    assert MADE_UP_SECRET not in f"{caught.value} {caught.value.azure_message}"


@pytest.mark.asyncio
async def test_a_busy_lock_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def busy(_key: int, **_: Any) -> AsyncIterator[bool]:
        yield False

    monkeypatch.setattr(migrate_writes, "advisory_lock", busy)
    with respx.mock(assert_all_called=False) as mock:
        login = _login(mock)
        with pytest.raises(AzureConflictError, match="MEHO sent nothing"):
            await _run("aks", "create")

    assert not login.called


# ----------------------------------------------------------------------
# Reads
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_show_avs_gives_the_nodes_the_cost_and_each_machine() -> None:
    with respx.mock() as mock:
        _show_routes(mock, "avs")
        result = await _run("avs", "show")

    assert (result["done"], result["failed"], result["truncated"]) == (True, False, False)
    found = result["assessment"]
    assert found["nodes"] == [
        {"node_type": "AV36P", "count": 3, "raid_level": "Ftt1Raid1", "monthly_cost": 9088.5}
    ]
    assert (found["node_count"], found["monthly_cost"]) == (3, 9208.5)
    assert found["vcf_byol"] is True
    assert found["readiness_summary"] == {"suitable": 1, "conditionallySuitable": 1}
    assert found["cost_components"]["MonthlyAvsNetworkCost"] == 120
    first = result["value"][0]
    assert first["display_name"] == "example-vm-01"
    assert (first["readiness"], first["storage_in_use_gb"]) == ("Suitable", 80.5)
    assert first["cpu_utilization_percent"] is None  # Azure sent none: not 0
    assert "recommended_size" not in first


@pytest.mark.asyncio
async def test_show_sql_gives_the_totals_and_the_numbers_of_the_recommended_target() -> None:
    with respx.mock() as mock:
        _show_routes(mock, "sql")
        result = await _run("sql", "show")

    assert result["truncated"] is False
    assert result["summary"]["database_count"] == 10
    assert result["summary"]["targets"]["recommended"] == {
        "readiness_summary": {"suitableForSqlMI": 2},
        "monthly_compute_cost": 401,
        "monthly_storage_cost": 18,
        "monthly_license_cost": 60,
        "monthly_security_cost": 0.0,
    }
    row = result["value"][0]
    assert row["recommended_target"] == "AzureSqlManagedInstance"
    assert (row["monthly_compute_cost"], row["monthly_storage_cost"]) == (200.5, 9)
    assert (row["machine_name"], row["user_databases"]) == ("example-sql-01", 5)


@pytest.mark.asyncio
async def test_show_sql_with_an_unknown_target_gives_no_cost() -> None:
    odd = _instance(1)
    odd["properties"]["recommendedAzureSqlTargetType"] = "SomethingNew"
    with respx.mock() as mock:
        _show_routes(mock, "sql", assessedSqlInstances=_list(odd))
        result = await _run("sql", "show")

    row = result["value"][0]
    assert row["recommended_target"] == "SomethingNew"
    assert row["monthly_compute_cost"] is None


@pytest.mark.asyncio
async def test_show_aks_gives_the_clusters_and_the_advice_per_web_app() -> None:
    with respx.mock() as mock:
        _show_routes(mock, "aks")
        result = await _run("aks", "show")

    assert result["truncated"] is False
    assert (result["assessment"]["group"], result["assessment"]["status"]) == (GROUP, "Completed")
    assert result["summary"]["readiness_per_target"] == {
        "AKS": {"Ready": 1, "ReadyWithConditions": 1}
    }
    assert result["clusters"]["count"] == 1
    assert result["clusters"]["items"][0]["node_pools"][0]["node_size"] == "Standard_D4s_v5"
    row = result["value"][0]
    assert (row["readiness"], row["failed_checks"]) == ("ReadyWithConditions", ["OldFramework"])
    assert (row["cluster"], row["monthly_cost"]) == ("example-cluster", 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_show_follows_every_page(kind: str) -> None:
    part = f"{_path(kind)}/{ROWS_PART[kind]}"
    link = f"{ARM_BASE}{part}?api-version=2024-01-15&continuationToken=2"
    with respx.mock() as mock:
        routes = _show_routes(mock, kind)
        routes[ROWS_PART[kind]].mock(
            side_effect=[_list(ROW[kind](1), next_link=link), _list(ROW[kind](2))]
        )
        result = await _run(kind, "show")

    assert len(result["value"]) == 2
    assert result["truncated"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_next_page_outside_the_subscription_is_not_read(kind: str) -> None:
    """The first page is not returned as if it were everything."""
    link = f"{ARM_BASE}{_path(kind, SUBSCRIPTION_B)}/{ROWS_PART[kind]}?continuationToken=2"
    with respx.mock(assert_all_called=False) as mock:
        _show_routes(mock, kind, **{ROWS_PART[kind]: _list(ROW[kind](1), next_link=link)})
        other = _arm(mock, "GET", f"{_path(kind, SUBSCRIPTION_B)}/{ROWS_PART[kind]}")
        result = await _run(kind, "show")

    assert not other.called
    assert result["value"] == []
    assert [what for what, _ in _reasons(result)] == [ROWS_NAME[kind]]
    assert result["truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "part", "what"),
    [
        ("avs", "avsAssessedMachines", "machines"),
        ("sql", "summaries", "summary"),
        ("sql", "assessedSqlInstances", "SQL instances"),
        ("aks", "summaries", "summary"),
        ("aks", "clusters", "clusters"),
        ("aks", "assessedWebApps", "web apps"),
    ],
)
@pytest.mark.parametrize("status", [403, 404, 500])
async def test_a_part_that_cannot_be_read_is_named_and_not_shown_as_empty(
    kind: str, part: str, what: str, status: int
) -> None:
    with respx.mock() as mock:
        _show_routes(mock, kind, **{part: _error(status, "Example")})
        result = await _run(kind, "show")

    assert result["truncated"] is True
    assert [name for name, _ in _reasons(result)] == [what]
    assert result["assessment"]["status"] == "Completed"
    if what == "summary":
        assert result["summary"] is None
    elif what == "clusters":
        assert result["clusters"] == {"count": None, "items": []}
    else:
        assert result["value"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("status", ["Created", "Running", "Invalid", None])
async def test_results_of_an_assessment_that_is_not_computed_are_not_read(
    kind: str, status: Any
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        routes = _show_routes(mock, kind, _assessment(kind, status))
        result = await _run(kind, "show")

    assert not any(route.called for route in routes.values())
    assert (result["done"], result["failed"]) == (False, status == "Invalid")
    assert result["value"] == []
    assert _reasons(result) == [("results", "not_computed")]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_an_empty_list_where_azure_counts_rows_is_named(kind: str) -> None:
    with respx.mock() as mock:
        _show_routes(mock, kind, **{ROWS_PART[kind]: _list()})
        result = await _run(kind, "show")

    assert result["value"] == []
    assert _reasons(result) == [(ROWS_NAME[kind], "no_rows")]


@pytest.mark.asyncio
async def test_an_assessment_of_no_machines_is_complete() -> None:
    with respx.mock() as mock:
        _show_routes(
            mock, "avs", _assessment("avs", numberOfMachines=0), avsAssessedMachines=_list()
        )
        result = await _run("avs", "show")

    assert (result["value"], result["truncated"]) == ([], False)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["sql", "aks"])
@pytest.mark.parametrize("count", [0, 2])
async def test_any_number_of_summaries_but_one_is_not_guessed(kind: str, count: int) -> None:
    items = [{"name": f"s{n}", "properties": SUMMARY[kind]} for n in range(count)]
    with respx.mock() as mock:
        _show_routes(mock, kind, summaries=_list(*items))
        result = await _run(kind, "show")

    assert result["summary"] is None
    assert _reasons(result) == [("summary", "not_one_summary")]
    assert len(result["value"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("body", [{}, [], None, "text", {"properties": None}, {"properties": []}])
async def test_an_answer_that_is_not_an_assessment_is_an_error(kind: str, body: Any) -> None:
    with respx.mock(assert_all_called=False) as mock:
        _login(mock)
        _arm(mock, "GET", _path(kind)).mock(
            return_value=httpx.Response(200, content=json.dumps(body))
        )
        with pytest.raises(AzureRequestError):
            await _run(kind, "show")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_wrong_types_inside_an_answer_become_null_not_numbers(kind: str) -> None:
    """Azure text is data: an odd shape never breaks the read or becomes a 0."""
    bad = {"name": 7, "properties": {key: ["x"] for key in ROW[kind](1)["properties"]}}
    with respx.mock() as mock:
        _show_routes(mock, kind, **{ROWS_PART[kind]: _list(bad)})
        result = await _run(kind, "show")

    (row,) = result["value"]
    assert row["name"] is None
    assert row["readiness"] is None
    assert not any(value == 0 for value in row.values() if isinstance(value, int | float))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_missing_assessment_is_not_found(kind: str) -> None:
    with respx.mock() as mock:
        _login(mock)
        _arm(mock, "GET", _path(kind)).mock(return_value=_error(404, "ResourceNotFound"))
        with pytest.raises(AzureNotFoundError):
            await _run(kind, "show")


# ----------------------------------------------------------------------
# A second target
# ----------------------------------------------------------------------


def _target_b() -> AzureTargetStub:
    return AzureTargetStub(name="azure-sub-b", extras={"subscription_id": SUBSCRIPTION_B})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_same_names_on_a_second_target_stay_in_its_subscription(
    kind: str, _locks: dict[int, asyncio.Lock]
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        _login(mock)
        first = _arm(mock, "GET", _path(kind)).respond(200, json=_assessment(kind))
        _arm(mock, "GET", _path(kind, SUBSCRIPTION_B)).mock(
            side_effect=[_error(404), _ok(_assessment(kind, subscription=SUBSCRIPTION_B))]
        )
        put_a = _arm(mock, "PUT", _path(kind)).respond(200, json={})
        put_b = _arm(mock, "PUT", _path(kind, SUBSCRIPTION_B)).respond(201, json={})
        result_b = await _run(kind, "create", target=_target_b())
        assert not first.called
        result_a = await _run(kind, "create")

    assert put_b.call_count == 1
    assert not put_a.called
    assert SUBSCRIPTION_A not in put_b.calls.last.request.content.decode()
    assert (result_b["state"], result_a["state"]) == ("created", "existing")
    assert SUBSCRIPTION_B in result_b["assessment"]["id"]
    assert len(_locks) == 2  # one lock per assessment, not per name


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_read_on_a_second_target_never_reads_the_first(kind: str) -> None:
    with respx.mock(assert_all_called=False) as mock:
        _show_routes(mock, kind)
        first = _arm(mock, "GET", _path(kind)).respond(200, json=_assessment(kind))
        _arm(mock, "GET", _path(kind, SUBSCRIPTION_B)).mock(return_value=_error(404))
        with pytest.raises(AzureNotFoundError):
            await _run(kind, "show", target=_target_b())

    assert not first.called


# ----------------------------------------------------------------------
# The operation table
# ----------------------------------------------------------------------


def test_creates_wait_for_approval_and_shows_are_safe_reads() -> None:
    levels = {op.op_id: (op.safety_level, op.requires_approval, op.effect) for op in ASSESSMENT_OPS}

    assert levels == {
        f"azure.migrate.{kind}_assessment.{verb}": level
        for kind in KINDS
        for verb, level in (
            ("create", ("caution", True, "change")),
            ("show", ("safe", False, "read")),
        )
    }


def test_the_operations_have_their_own_group_and_its_text_names_the_appliance() -> None:
    text = WHEN_TO_USE["migrate_assessment"]
    for op in ASSESSMENT_OPS:
        assert op.group_key == "migrate_assessment"
        assert getattr(MigrateOps, op.handler_attr) is getattr(AzureConnector, op.handler_attr)
    assert "appliance" in text


def test_every_example_and_test_call_passes_its_schema() -> None:
    for kind in KINDS:
        assert validate_params(_op(kind, "create").parameter_schema, CREATE[kind]) == []
        assert validate_params(_op(kind, "show").parameter_schema, SHOW[kind]) == []
    for op in ASSESSMENT_OPS:
        for example in op.parameter_schema.get("examples", []):
            assert validate_params(op.parameter_schema, example) == [], op.op_id


@pytest.mark.parametrize("verb", ["create", "show"])
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("bad", ["../x", "a/b", "a?b", "a%2Fb", "", None, 7])
def test_names_that_could_change_the_path_are_refused(kind: str, verb: str, bad: Any) -> None:
    good = (CREATE if verb == "create" else SHOW)[kind]
    schema = _op(kind, verb).parameter_schema
    for field in ("project", "assessment", *(["group"] if "group" in good else [])):
        assert validate_params(schema, {**good, field: bad}), field


@pytest.mark.parametrize(
    ("kind", "bad"),
    [
        ("avs", {"node_types": []}),
        ("avs", {"node_types": ["AV99"]}),
        ("avs", {"node_types": ["AV36", "AV36"]}),
        ("avs", {"node_types": "AV36"}),
        ("avs", {"hybrid_benefit": True}),
        ("sql", {"node_types": ["AV36"]}),
        ("sql", {"hybrid_benefit": "yes"}),
        ("aks", {"hybrid_benefit": True}),
        ("aks", {"region": "West Europe"}),
        ("aks", {"comfort_factor": 3}),
    ],
)
def test_a_create_refuses_settings_its_kind_does_not_have(kind: str, bad: dict[str, Any]) -> None:
    assert validate_params(_op(kind, "create").parameter_schema, {**CREATE[kind], **bad})


def test_an_avs_create_needs_the_node_types() -> None:
    assert validate_params(_op("avs", "create").parameter_schema, _COMMON)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_result_has_exactly_the_described_fields(kind: str) -> None:
    """The response schema is what an AI reads, so it must match the real result."""
    with respx.mock() as mock:
        _show_routes(mock, kind)
        result = await _run(kind, "show")

    described = _op(kind, "show").response_schema["properties"]
    assert set(result) == set(described)
    hinted = _op(kind, "show").llm_instructions["result_objects"]["objects"]
    assert all(set(fields) <= set(result[block]) for block, fields in hinted.items())
    assert set(result["assessment"]) == set(described["assessment"]["properties"])
    assert set(result["value"][0]) == set(described["value"]["items"]["properties"])
    if "summary" in result:
        assert set(result["summary"]) == set(described["summary"]["properties"])


# ----------------------------------------------------------------------
# Through the dispatcher
# ----------------------------------------------------------------------


class _FakeValkey:
    """In-memory async Valkey stand-in for the result handle store."""

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}

    async def set(self, name: str, value: Any, ex: int | None = None) -> None:
        self.store[name] = value if isinstance(value, bytes) else str(value).encode()

    async def get(self, name: str) -> bytes | None:
        return self.store.get(name)


@pytest.fixture
def _dispatch_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Register the Azure connector and use the real reducer with an in-memory store."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setattr(
        "meho_backplane.operations.typed_register.encode_endpoint_text",
        AsyncMock(return_value=[0.1] * 384),
    )
    get_settings.cache_clear()
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()
    register_connector_v2(
        product=AZURE_PRODUCT, version=AZURE_VERSION, impl_id=AZURE_IMPL_ID, cls=AzureConnector
    )
    register_connector_v2(product=AZURE_PRODUCT, version="", impl_id="", cls=AzureConnector)
    store = ResultHandleStore(_FakeValkey())  # type: ignore[arg-type]
    set_default_reducer(JsonFluxReducer(sample_size=5, store=store))
    yield
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()
    get_settings.cache_clear()


async def _dispatch(op_id: str, params: dict[str, Any]) -> Any:
    await register_azure_typed_operations()
    instance = get_or_create_connector_instance(AzureConnector)
    assert isinstance(instance, AzureConnector)
    instance._credentials_loader = CountingLoader()
    return await dispatch(
        operator=operator(),
        connector_id=AZURE_CONNECTOR_ID,
        op_id=op_id,
        target=AzureTargetStub(),
        params=params,
    )


@pytest.mark.usefixtures("_dispatch_env")
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_sixty_rows_come_back_as_a_stored_result_with_the_totals_inline(kind: str) -> None:
    changed = {ROWS_PART[kind]: _list(*(ROW[kind](number) for number in range(60)))}
    if kind == "aks":
        changed["clusters"] = _error(403, "AuthorizationFailed")
    with respx.mock() as mock:
        _show_routes(mock, kind, **changed)
        result = await _dispatch(f"azure.migrate.{kind}_assessment.show", SHOW[kind])

    assert result.status == "ok", result.error
    assert result.handle is not None, "60 rows should come back as a stored result"
    inline = result.result
    assert inline["row_count"] == 60
    assert inline["assessment"]["status"] == "Completed"
    assert inline["truncated"] is (kind == "aks")
    if kind != "avs":
        assert inline["summary"]["machine_count" if kind == "sql" else "web_app_count"] == 2
    if kind == "aks":
        assert inline["clusters"]["count"] is None
        assert inline["omissions"]["items"][0]["reason"] == "no_permission"


@pytest.mark.usefixtures("_dispatch_env")
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_create_without_approval_sends_nothing(kind: str) -> None:
    with respx.mock(assert_all_called=False) as mock:
        login = _login(mock)
        result = await _dispatch(f"azure.migrate.{kind}_assessment.create", CREATE[kind])

    assert result.status == "awaiting_approval", result.error
    assert not login.called
