# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Azure VMware Solution, SQL and AKS assessments of Azure Migrate: bodies and rows.

The Azure VM assessment is in
:mod:`meho_backplane.connectors.azure.migrate_writes`. The three kinds here
use the same steps: :func:`~.migrate_writes.create_and_follow` makes the
assessment (a ``PUT`` with the caller's name) and reads it until Azure has
computed it. The operation table is in
:mod:`meho_backplane.connectors.azure.migrate_assessment_ops`.

Each ``*_show_impl`` reads the assessment first, then its results. Results of
an assessment that Azure has not computed are not read: ``value`` is empty
then, ``truncated`` is true and ``omissions`` says why. A part that cannot be
read becomes an omission too, never an empty list that looks complete.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.azure._errors import AzureRequestError
from meho_backplane.connectors.azure._paths import (
    MIGRATE_AKS_ASSESSMENT_PATH,
    MIGRATE_AKS_CLUSTERS_PATH,
    MIGRATE_AKS_SUMMARIES_PATH,
    MIGRATE_AKS_WEB_APPS_PATH,
    MIGRATE_API_VERSION,
    MIGRATE_AVS_ASSESSMENT_PATH,
    MIGRATE_AVS_MACHINES_PATH,
    MIGRATE_GROUP_PATH,
    MIGRATE_SQL_ASSESSMENT_PATH,
    MIGRATE_SQL_INSTANCES_PATH,
    MIGRATE_SQL_SUMMARIES_PATH,
)
from meho_backplane.connectors.azure.migrate_jobs import site_path
from meho_backplane.connectors.azure.migrate_reads import _Reader, assessment_params
from meho_backplane.connectors.azure.migrate_rows import (
    _flag,
    _names,
    _number,
    _props,
    _readiness_summary,
    _text,
    assessed_machine_row,
    migrate_name_param,
    project_params,
    sort_by_source_and_name,
)
from meho_backplane.connectors.azure.migrate_writes import (
    _PAY_AS_YOU_GO_OFFER,
    ASSESSMENT_COMPUTED_STATUSES,
    ASSESSMENT_FAILED_STATUSES,
    PRICING_VALUES,
    SIZING_VALUES,
    create_and_follow,
    status_in,
)
from meho_backplane.connectors.azure.session import AzureTargetLike

if TYPE_CHECKING:
    from meho_backplane.connectors.azure.connector import AzureConnector

__all__ = [
    "AVS_NODE_TYPES",
    "aks_assessment_create_impl",
    "aks_assessment_show_impl",
    "avs_assessment_create_impl",
    "avs_assessment_show_impl",
    "sql_assessment_create_impl",
    "sql_assessment_show_impl",
]

#: The Azure VMware Solution node types the API version knows.
AVS_NODE_TYPES: Final[tuple[str, ...]] = ("AV36", "AV36P", "AV52", "AV64")

#: The failures to tolerate and RAID levels the Azure portal selects by default.
_AVS_RAID_LEVELS: Final[tuple[str, ...]] = ("Ftt1Raid1", "Ftt2Raid6")

#: Virtual cores per physical core. Azure warns about slow VMs above 4.
_AVS_VCPU_PER_CORE: Final[float] = 4.0

#: AKS names the reserved terms differently from the other kinds.
_AKS_SAVINGS: Final[Mapping[str, str]] = {
    "pay_as_you_go": "None",
    "reserved_1_year": "OneYearReserved",
    "reserved_3_year": "ThreeYearsReserved",
}

#: The block of an assessed SQL instance that holds the numbers of each target.
_SQL_TARGET_DETAILS: Final[Mapping[str, str]] = {
    "AzureSqlDatabase": "azureSqlDBSuitabilityDetails",
    "AzureSqlManagedInstance": "azureSqlMISuitabilityDetails",
    "AzureSqlVirtualMachine": "azureSqlVMSuitabilityDetails",
}


# ----------------------------------------------------------------------
# Bodies
# ----------------------------------------------------------------------


def _common(params: Mapping[str, Any]) -> dict[str, Any]:
    """The settings an Azure VMware Solution and a SQL assessment share."""
    return {
        "azureLocation": params["region"],
        "currency": params.get("currency", "EUR"),
        "sizingCriterion": SIZING_VALUES[params["sizing"]],
        "reservedInstance": PRICING_VALUES[params.get("pricing", "pay_as_you_go")],
        "scalingFactor": float(params.get("comfort_factor", 1.0)),
        "azureOfferCode": _PAY_AS_YOU_GO_OFFER,
        "percentile": "Percentile95",
        "timeRange": "Day",
    }


def _avs_body(params: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "properties": {
            **_common(params),
            "nodeTypes": list(params["node_types"]),
            "failuresToTolerateAndRaidLevelList": list(_AVS_RAID_LEVELS),
            "vcpuOversubscription": _AVS_VCPU_PER_CORE,
        }
    }


def _sql_body(params: Mapping[str, Any]) -> dict[str, Any]:
    common = _common(params)
    licensed = "Yes" if params.get("hybrid_benefit") else "No"
    return {
        "properties": {
            **common,
            "reservedInstanceForVm": common["reservedInstance"],
            "azureOfferCodeForVm": _PAY_AS_YOU_GO_OFFER,
            "osLicense": licensed,
            "sqlServerLicense": licensed,
            "environmentType": "Production",
            "optimizationLogic": "MinimizeCost",
        }
    }


def _aks_body(params: Mapping[str, Any], group_id: str) -> dict[str, Any]:
    return {
        "properties": {
            "scope": {"serverGroupId": group_id},
            "settings": {
                "azureLocation": params["region"],
                "currency": params.get("currency", "EUR"),
                "sizingCriteria": SIZING_VALUES[params["sizing"]],
                "savingsOptions": _AKS_SAVINGS[params.get("pricing", "pay_as_you_go")],
                "scalingFactor": float(params.get("comfort_factor", 1.0)),
                "environmentType": "Production",
                "licensingProgram": "Default",
                "category": "All",
                "consolidation": "Full",
                "pricingTier": "Standard",
                "performanceData": {"timeRange": "Day", "percentile": "Percentile95"},
            },
        }
    }


# ----------------------------------------------------------------------
# Rows
# ----------------------------------------------------------------------


def _block(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _blocks(value: object) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _head(item: Mapping[str, Any], settings: Mapping[str, Any], times: Mapping[str, Any]) -> Any:
    """The fields every kind of assessment has. AKS keeps them in two other blocks."""
    return {
        "name": _text(item.get("name")),
        "id": _text(item.get("id")),
        "status": _text(times.get("status")),
        "sizing_criterion": _text(
            settings.get("sizingCriterion") or settings.get("sizingCriteria")
        ),
        "region": _text(settings.get("azureLocation")),
        "currency": _text(settings.get("currency")),
        "comfort_factor": _number(settings.get("scalingFactor")),
        "confidence_rating_percent": _number(times.get("confidenceRatingInPercentage")),
        "prices_timestamp": _text(times.get("pricesTimestamp")),
        "created": _text(times.get("createdTimestamp")),
        "updated": _text(times.get("updatedTimestamp")),
    }


def _avs_row(item: Mapping[str, Any]) -> dict[str, Any]:
    props = _props(item)
    return {
        **_head(item, props, props),
        "reserved_instance": _text(props.get("reservedInstance")),
        "vcf_byol": _flag(props.get("isVcfByolEnabled")),
        "machine_count": _number(props.get("numberOfMachines")),
        "readiness_summary": _readiness_summary(props.get("suitabilitySummary")),
        "readiness": _text(props.get("suitability")),
        "readiness_explanation": _text(props.get("suitabilityExplanation")),
        "node_count": _number(props.get("numberOfNodes")),
        "nodes": [
            {
                "node_type": _text(node.get("nodeType")),
                "count": _number(node.get("nodeNumber")),
                "raid_level": _text(node.get("fttRaidLevel")),
                "monthly_cost": _number(node.get("monthlyPrice")),
            }
            for node in _blocks(props.get("avsEstimatedNodes"))
        ],
        "limiting_factor": _text(props.get("limitingFactor")),
        "cpu_utilization_percent": _number(props.get("cpuUtilization")),
        "memory_utilization_percent": _number(props.get("ramUtilization")),
        "storage_utilization_percent": _number(props.get("storageUtilization")),
        "monthly_cost": _number(props.get("totalMonthlyCost")),
        "cost_components": {
            str(part.get("name")): _number(part.get("value"))
            for part in _blocks(props.get("costComponents"))
        },
    }


#: Fields of an assessed Azure VM that an Azure VMware Solution machine does not have.
_VM_ONLY: Final[frozenset[str]] = frozenset(
    {"recommended_size", "monthly_compute_cost", "monthly_storage_cost", "monthly_bandwidth_cost"}
)


def _avs_machine_row(item: Mapping[str, Any]) -> dict[str, Any]:
    row = {key: value for key, value in assessed_machine_row(item).items() if key not in _VM_ONLY}
    row["storage_in_use_gb"] = _number(_props(item).get("storageInUseGB"))
    return row


def _sql_row(item: Mapping[str, Any]) -> dict[str, Any]:
    props = _props(item)
    return {
        **_head(item, props, props),
        "reserved_instance": _text(props.get("reservedInstance")),
        "windows_hybrid_benefit": _text(props.get("osLicense")),
        "sql_hybrid_benefit": _text(props.get("sqlServerLicense")),
        "optimization": _text(props.get("optimizationLogic")),
    }


def _sql_summary(props: Mapping[str, Any]) -> dict[str, Any]:
    """Azure's totals. ``targets`` has one entry per target, ``recommended`` is the mix."""
    return {
        "machine_count": _number(props.get("numberOfMachines")),
        "instance_count": _number(props.get("numberOfSqlInstances")),
        "database_count": _number(props.get("numberOfSqlDatabases")),
        "targets": {
            str(target): {
                "readiness_summary": _readiness_summary(_block(data).get("suitabilitySummary")),
                "monthly_compute_cost": _number(_block(data).get("monthlyComputeCost")),
                "monthly_storage_cost": _number(_block(data).get("monthlyStorageCost")),
                "monthly_license_cost": _number(_block(data).get("monthlyLicenseCost")),
                "monthly_security_cost": _number(_block(data).get("monthlySecurityCost")),
            }
            for target, data in _block(props.get("assessmentSummary")).items()
        },
    }


def _sql_instance_row(item: Mapping[str, Any]) -> dict[str, Any]:
    props = _props(item)
    target = _text(props.get("recommendedAzureSqlTargetType"))
    numbers = _block(props.get(_SQL_TARGET_DETAILS.get(target or "", "")))
    return {
        "name": _text(item.get("name")),
        "instance_name": _text(props.get("instanceName")),
        "machine_name": _text(props.get("machineName")),
        "sql_edition": _text(props.get("sqlEdition")),
        "sql_version": _text(props.get("sqlVersion")),
        "cores": _number(props.get("numberOfCoresAllocated")),
        "user_databases": _number(
            _block(props.get("databaseSummary")).get("numberOfUserDatabases")
        ),
        "recommended_target": target,
        "readiness": _text(props.get("recommendedSuitability")),
        "monthly_compute_cost": _number(numbers.get("monthlyComputeCost")),
        "monthly_storage_cost": _number(numbers.get("monthlyStorageCost")),
        "confidence_rating_percent": _number(props.get("confidenceRatingInPercentage")),
    }


def _aks_row(item: Mapping[str, Any]) -> dict[str, Any]:
    props = _props(item)
    settings, details = _block(props.get("settings")), _block(props.get("details"))
    group = _names([_block(props.get("scope")).get("serverGroupId")])
    return {
        **_head(item, settings, details),
        "group": group[0] if group else None,
        "savings_option": _text(settings.get("savingsOptions")),
        "pricing_tier": _text(settings.get("pricingTier")),
        "machine_count": _number(details.get("machineCount")),
        "web_server_count": _number(details.get("webServerCount")),
        "web_app_count": _number(details.get("webAppCount")),
        "monthly_cost": _number(details.get("totalMonthlyCost")),
    }


def _aks_summary(props: Mapping[str, Any]) -> dict[str, Any]:
    totals = _block(props.get("aksAssessmentSummary"))
    return {
        "machine_count": _number(totals.get("machineCount")),
        "web_server_count": _number(totals.get("webServerCount")),
        "web_app_count": _number(totals.get("webAppCount")),
        "readiness_per_target": {
            str(target): _readiness_summary(counts)
            for target, counts in _block(props.get("suitabilityPerTarget")).items()
        },
        "monthly_cost": _number(totals.get("totalMonthlyCost")),
        "monthly_compute_cost": _number(props.get("monthlyComputeCost")),
        "monthly_storage_cost": _number(props.get("monthlyStorageCost")),
    }


def _cluster_row(item: Mapping[str, Any]) -> dict[str, Any]:
    props = _props(item)
    return {
        "name": _text(props.get("name")) or _text(item.get("name")),
        "region": _text(props.get("region")),
        "pod_count": _number(props.get("podCount")),
        "monthly_cost": _number(props.get("monthlyCost")),
        "node_pools": [
            {
                "name": _text(pool.get("name")),
                "mode": _text(pool.get("mode")),
                "os_type": _text(pool.get("osType")),
                "node_size": _text(pool.get("armSkuName")),
                "node_count": _number(pool.get("nodeCount")),
                "monthly_cost": _number(pool.get("monthlyCost")),
            }
            for pool in _blocks(props.get("nodePools"))
        ],
    }


def _web_app_row(item: Mapping[str, Any]) -> dict[str, Any]:
    props = _props(item)
    found, advice = (
        _block(props.get("suitabilityResult")),
        _block(props.get("recommendationResult")),
    )
    return {
        "name": _text(item.get("name")),
        "display_name": _text(props.get("displayName")),
        "type": _text(props.get("webAppType")),
        "web_server": _text(props.get("webServerDisplayName")),
        "machine_name": _text(props.get("machineDisplayName")),
        "readiness": _text(found.get("readiness")),
        "failed_checks": [
            name
            for check in _blocks(found.get("failedChecks"))
            if (name := _text(check.get("name")))
        ],
        "cluster": _text(advice.get("clusterName")),
        "node_pool": _text(advice.get("nodePoolName")),
        "node_size": _text(advice.get("nodePoolArmSkuName")),
        "monthly_cost": _number(advice.get("approxMonthlyCost")),
    }


# ----------------------------------------------------------------------
# Creates
# ----------------------------------------------------------------------


async def avs_assessment_create_impl(
    connector: AzureConnector, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
) -> dict[str, Any]:
    """``azure.migrate.avs_assessment.create``: make it and follow it until it is computed."""
    names = assessment_params(params)
    return await create_and_follow(
        connector,
        operator,
        target,
        site_path(target, MIGRATE_AVS_ASSESSMENT_PATH, **names),
        _avs_body(params),
        name=names["assessment"],
        to_row=_avs_row,
        read_op="azure.migrate.avs_assessment.show",
    )


async def sql_assessment_create_impl(
    connector: AzureConnector, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
) -> dict[str, Any]:
    """``azure.migrate.sql_assessment.create``: make it and follow it until it is computed."""
    names = assessment_params(params)
    return await create_and_follow(
        connector,
        operator,
        target,
        site_path(target, MIGRATE_SQL_ASSESSMENT_PATH, **names),
        _sql_body(params),
        name=names["assessment"],
        to_row=_sql_row,
        read_op="azure.migrate.sql_assessment.show",
    )


async def aks_assessment_create_impl(
    connector: AzureConnector, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
) -> dict[str, Any]:
    """``azure.migrate.aks_assessment.create``: make it and follow it until it is computed."""
    names = assessment_params(params)
    group_id = site_path(target, MIGRATE_GROUP_PATH, **names)
    return await create_and_follow(
        connector,
        operator,
        target,
        site_path(target, MIGRATE_AKS_ASSESSMENT_PATH, **names),
        _aks_body(params, group_id),
        name=names["assessment"],
        to_row=_aks_row,
        read_op="azure.migrate.aks_assessment.show",
    )


# ----------------------------------------------------------------------
# Reads
# ----------------------------------------------------------------------


async def _read_one(reader: _Reader, path: str) -> Mapping[str, Any]:
    """Azure's answer for one assessment. An answer that is not an assessment is an error."""
    payload: object = await reader.connector.arm_get(
        reader.target, path, operator=reader.operator, api_version=MIGRATE_API_VERSION
    )
    if isinstance(payload, Mapping) and isinstance(payload.get("properties"), Mapping):
        return payload
    raise AzureRequestError(
        f"Azure target {reader.target.name!r}: Azure's answer is not an assessment.",
        http_status=502,
        azure_error_code=None,
        azure_message=None,
        remediation="Try again. If it stays, look at the assessment in the Azure portal.",
    )


def _computed(reader: _Reader, assessment: Mapping[str, Any]) -> bool:
    """True when Azure has computed the assessment. If not, an omission says so."""
    if status_in(assessment, ASSESSMENT_COMPUTED_STATUSES):
        return True
    reader.omit(
        "results",
        "not_computed",
        "Azure has not computed this assessment (see assessment.status), so MEHO read no "
        "results. Numbers in assessment are not final.",
    )
    return False


async def _rows(
    reader: _Reader, path: str, what: str, expected: object
) -> list[Mapping[str, Any]] | None:
    """The rows of one result list. An empty list that should have rows is an omission."""
    items = await reader.part(path, MIGRATE_API_VERSION, what)
    if items == [] and isinstance(expected, int | float) and expected > 0:
        reader.omit(
            what,
            "no_rows",
            f"Azure counts {expected:g} {what} in this assessment but listed none. Try again.",
        )
        return None
    return items


async def _summary(reader: _Reader, path: str) -> Mapping[str, Any] | None:
    """The properties of the assessment's one summary, or ``None`` with an omission."""
    items = await reader.part(path, MIGRATE_API_VERSION, "summary")
    if items is None:
        return None
    if len(items) != 1:
        reader.omit(
            "summary",
            "not_one_summary",
            f"Azure returned {len(items)} summaries where MEHO expects one, so MEHO shows none.",
        )
        return None
    return _props(items[0])


def _result(
    reader: _Reader, assessment: dict[str, Any], rows: list[dict[str, Any]], **blocks: Any
) -> dict[str, Any]:
    return {
        "done": status_in(assessment, ASSESSMENT_COMPUTED_STATUSES),
        "failed": status_in(assessment, ASSESSMENT_FAILED_STATUSES),
        **reader.result(rows, assessment=assessment, **blocks),
    }


async def avs_assessment_show_impl(
    connector: AzureConnector, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
) -> dict[str, Any]:
    """``azure.migrate.avs_assessment.show``: nodes, cost and the readiness of each machine."""
    names = assessment_params(params)
    reader = _Reader(connector, operator, target)
    assessment = _avs_row(
        await _read_one(reader, reader.path(MIGRATE_AVS_ASSESSMENT_PATH, **names))
    )
    items = None
    if _computed(reader, assessment):
        items = await _rows(
            reader,
            reader.path(MIGRATE_AVS_MACHINES_PATH, **names),
            "machines",
            assessment["machine_count"],
        )
    return _result(
        reader, assessment, sort_by_source_and_name(_avs_machine_row(item) for item in items or ())
    )


async def sql_assessment_show_impl(
    connector: AzureConnector, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
) -> dict[str, Any]:
    """``azure.migrate.sql_assessment.show``: totals per target and the advice per instance."""
    names = assessment_params(params)
    reader = _Reader(connector, operator, target)
    assessment = _sql_row(
        await _read_one(reader, reader.path(MIGRATE_SQL_ASSESSMENT_PATH, **names))
    )
    summary, items = None, None
    if _computed(reader, assessment):
        found = await _summary(reader, reader.path(MIGRATE_SQL_SUMMARIES_PATH, **names))
        summary = None if found is None else _sql_summary(found)
        items = await _rows(
            reader,
            reader.path(MIGRATE_SQL_INSTANCES_PATH, **names),
            "SQL instances",
            summary["instance_count"] if summary else None,
        )
    rows = [_sql_instance_row(item) for item in items or ()]
    return _result(reader, assessment, rows, summary=summary)


async def aks_assessment_show_impl(
    connector: AzureConnector, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
) -> dict[str, Any]:
    """``azure.migrate.aks_assessment.show``: totals, clusters and the advice per web app."""
    names = {
        **project_params(params),
        "assessment": migrate_name_param(params, "assessment"),
    }
    reader = _Reader(connector, operator, target)
    assessment = _aks_row(
        await _read_one(reader, reader.path(MIGRATE_AKS_ASSESSMENT_PATH, **names))
    )
    summary, clusters, items = None, None, None
    if _computed(reader, assessment):
        found = await _summary(reader, reader.path(MIGRATE_AKS_SUMMARIES_PATH, **names))
        summary = None if found is None else _aks_summary(found)
        clusters = await reader.part(
            reader.path(MIGRATE_AKS_CLUSTERS_PATH, **names), MIGRATE_API_VERSION, "clusters"
        )
        items = await _rows(
            reader,
            reader.path(MIGRATE_AKS_WEB_APPS_PATH, **names),
            "web apps",
            assessment["web_app_count"],
        )
    return _result(
        reader,
        assessment,
        [_web_app_row(item) for item in items or ()],
        summary=summary,
        clusters={
            "count": None if clusters is None else len(clusters),
            "items": [_cluster_row(item) for item in clusters or ()],
        },
    )
