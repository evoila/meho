# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Azure VMware Solution, SQL and AKS assessments: the operation table.

These operations have their own group, ``migrate_assessment``.
:mod:`meho_backplane.connectors.azure.migrate` adds :data:`ASSESSMENT_OPS` to
its table and :class:`MigrateAssessmentOps` to its mixin. Each kind has a
``create`` (``caution``, waits for a person's approval) and a ``show`` (a
``safe`` read). The bodies are in
:mod:`meho_backplane.connectors.azure.migrate_assessments`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, cast

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.azure._model import TEXT_OR_NULL, AzureTypedOp
from meho_backplane.connectors.azure.migrate_assessments import AVS_NODE_TYPES
from meho_backplane.connectors.azure.migrate_schemas import (
    _ORIGIN,
    _fields,
    _list_response,
    params_schema,
)
from meho_backplane.connectors.azure.migrate_write_ops import (
    _GROUP_PRECONDITIONS,
    _READ_TAGS,
    _TREAT_AS_DATA,
    _write,
)
from meho_backplane.connectors.azure.migrate_write_schemas import (
    ASSESSMENT_CREATE_PARAMS,
    ASSESSMENT_CREATE_RESPONSE,
)
from meho_backplane.connectors.azure.session import AzureTargetLike

if TYPE_CHECKING:
    from meho_backplane.connectors.azure.connector import AzureConnector

__all__ = ["ASSESSMENT_OPS", "ASSESSMENT_WHEN_TO_USE", "GROUP_ASSESSMENT", "MigrateAssessmentOps"]

#: These operations have their own group: with them, the ``migrate`` group would not
#: fit whole into the answer of ``list_operation_groups``.
GROUP_ASSESSMENT: Final[str] = "migrate_assessment"

#: The text of the group.
ASSESSMENT_WHEN_TO_USE: Final[dict[str, str]] = {
    GROUP_ASSESSMENT: (
        "Azure Migrate assessments for a target other than an Azure VM: Azure VMware Solution "
        "(avs: node type, node count, monthly cost), SQL Server on Azure SQL or on VMs (sql) "
        "and web apps on Azure Kubernetes Service (aks). Find the project, its resource group "
        "and the group of machines with azure.migrate.project.list and "
        "azure.migrate.group.list; Azure VM assessments are in the migrate group. Each create "
        "waits for approval as its preconditions say and is safe to run twice; read the "
        "result with the show operation of the same kind. SQL and AKS assessments need data "
        "that only the Azure Migrate appliance collects; a CSV import is not enough. The "
        "reads need the Reader role on the project's resource group, the creates the Azure "
        "Migrate Decide and Plan Expert role."
    ),
}

_APPLIANCE_ONLY: Final[str] = (
    "The servers must have been found by the Azure Migrate appliance: a CSV import has no "
    "data about {what}."
)

# ----------------------------------------------------------------------
# Schemas
# ----------------------------------------------------------------------

_NUMBER: Final[list[str]] = ["number", "null"]

_ASSESSMENT_NAME: Final[dict[str, Any]] = {
    **ASSESSMENT_CREATE_PARAMS["properties"]["assessment"],
    "description": "The assessment name, as given to the create operation of this kind.",
}


def _create_params(*left_out: str, **extra: dict[str, Any]) -> dict[str, Any]:
    """The parameters of the Azure VM assessment, without *left_out* and with *extra*."""
    shared = ASSESSMENT_CREATE_PARAMS["properties"]
    return {
        **ASSESSMENT_CREATE_PARAMS,
        "properties": {
            **{name: schema for name, schema in shared.items() if name not in left_out},
            "assessment": _ASSESSMENT_NAME,
            **extra,
        },
    }


def _show_params(*names: str) -> dict[str, Any]:
    schema = params_schema(*names)
    return {**schema, "properties": {**schema["properties"], "assessment": _ASSESSMENT_NAME}}


_AVS_PARAMS: Final[dict[str, Any]] = _create_params(
    "hybrid_benefit",
    node_types={
        "type": "array",
        "minItems": 1,
        "maxItems": len(AVS_NODE_TYPES),
        "uniqueItems": True,
        "items": {
            "type": "string",
            "enum": list(AVS_NODE_TYPES),
            "description": "One Azure VMware Solution node type.",
        },
        "description": (
            "The node types Azure may choose from. Name only types that the region offers; "
            "azure.avs.quota.show and Microsoft's region page help to choose."
        ),
    },
)
_AVS_PARAMS["required"] = [*ASSESSMENT_CREATE_PARAMS["required"], "node_types"]
_AVS_PARAMS["examples"] = [{**ASSESSMENT_CREATE_PARAMS["examples"][0], "node_types": ["AV36P"]}]

_SQL_PARAMS: Final[dict[str, Any]] = _create_params(
    hybrid_benefit={
        "type": "boolean",
        "description": (
            "True when the Windows and SQL Server licenses use Azure Hybrid Benefit. Default false."
        ),
    },
)

_AKS_PARAMS: Final[dict[str, Any]] = _create_params("hybrid_benefit")

_HEAD: Final[dict[str, tuple[Any, str]]] = {
    "name": (TEXT_OR_NULL, "The assessment name."),
    "id": (TEXT_OR_NULL, "The resource ID of the assessment."),
    "status": (
        TEXT_OR_NULL,
        "Completed means the numbers are ready; OutOfSync or OutDated means old.",
    ),
    "sizing_criterion": (TEXT_OR_NULL, "PerformanceBased or AsOnPremises."),
    "region": (TEXT_OR_NULL, "The Azure region the assessment prices for."),
    "currency": (TEXT_OR_NULL, "The currency of every cost."),
    "comfort_factor": (_NUMBER, "The safety margin on top of the usage."),
    "confidence_rating_percent": (_NUMBER, "Azure's confidence in the result."),
    "prices_timestamp": (TEXT_OR_NULL, "The date of the prices Azure used."),
    "created": (TEXT_OR_NULL, "When it was made (ISO 8601)."),
    "updated": (TEXT_OR_NULL, "When it last changed (ISO 8601)."),
}

_AVS_ROW: Final[dict[str, Any]] = _fields(
    **_HEAD,
    reserved_instance=(TEXT_OR_NULL, "None, RI1Year or RI3Year."),
    vcf_byol=(["boolean", "null"], "True when the cost leaves out the VMware license."),
    machine_count=(_NUMBER, "Machines in the assessment."),
    readiness_summary=("object", "Azure's count of machines per readiness."),
    readiness=(TEXT_OR_NULL, "Readiness of the whole assessment."),
    readiness_explanation=(TEXT_OR_NULL, "Why it is not ready, if it is not."),
    node_count=(_NUMBER, "Nodes Azure recommends."),
    nodes=("array", "Per node type: node_type, count, raid_level, monthly_cost."),
    limiting_factor=(TEXT_OR_NULL, "What decides the node count: CPU, memory or storage."),
    cpu_utilization_percent=(_NUMBER, "Expected CPU use of the nodes."),
    memory_utilization_percent=(_NUMBER, "Expected memory use of the nodes."),
    storage_utilization_percent=(_NUMBER, "Expected storage use of the nodes."),
    monthly_cost=(_NUMBER, "Total monthly cost."),
    cost_components=("object", "Azure's parts of the monthly cost, by name."),
)

_SQL_ROW: Final[dict[str, Any]] = _fields(
    **_HEAD,
    reserved_instance=(TEXT_OR_NULL, "None, RI1Year or RI3Year."),
    windows_hybrid_benefit=(TEXT_OR_NULL, "Yes when Windows uses Azure Hybrid Benefit."),
    sql_hybrid_benefit=(TEXT_OR_NULL, "Yes when SQL Server uses Azure Hybrid Benefit."),
    optimization=(TEXT_OR_NULL, "What Azure optimizes for, for example MinimizeCost."),
)

_AKS_ROW: Final[dict[str, Any]] = _fields(
    **_HEAD,
    group=(TEXT_OR_NULL, "The group of machines it assesses."),
    savings_option=(TEXT_OR_NULL, "None, OneYearReserved, ThreeYearsReserved..."),
    pricing_tier=(TEXT_OR_NULL, "The AKS pricing tier."),
    machine_count=(_NUMBER, "Machines in the assessment."),
    web_server_count=(_NUMBER, "Web servers in the assessment."),
    web_app_count=(_NUMBER, "Web apps in the assessment."),
    monthly_cost=(_NUMBER, "Total monthly cost."),
)

_AVS_MACHINE: Final[dict[str, Any]] = _fields(
    name=(TEXT_OR_NULL, "Azure's name of the assessed machine."),
    display_name=(TEXT_OR_NULL, "The machine name people see."),
    id=(TEXT_OR_NULL, "The resource ID of the assessed machine."),
    **{key: (value["type"], value["description"]) for key, value in _ORIGIN.items()},
    readiness=(TEXT_OR_NULL, "Suitable, ConditionallySuitable, NotSuitable, ReadinessUnknown."),
    readiness_explanation=(TEXT_OR_NULL, "Why the machine is not fully ready."),
    readiness_detail=(TEXT_OR_NULL, "More about the readiness."),
    cores=(_NUMBER, "CPU cores."),
    memory_mb=(_NUMBER, "Memory in MB."),
    os_name=(TEXT_OR_NULL, "The operating system name."),
    cpu_utilization_percent=(_NUMBER, "CPU use; null when Azure has none."),
    memory_utilization_percent=(_NUMBER, "Memory use; null when Azure has none."),
    confidence_rating_percent=(_NUMBER, "Azure's confidence in the result."),
    storage_in_use_gb=(_NUMBER, "Storage in use in GB."),
)

_SQL_INSTANCE: Final[dict[str, Any]] = _fields(
    name=(TEXT_OR_NULL, "Azure's name of the assessed instance (a GUID)."),
    instance_name=(TEXT_OR_NULL, "The SQL Server instance name."),
    machine_name=(TEXT_OR_NULL, "The machine it runs on."),
    sql_edition=(TEXT_OR_NULL, "The SQL Server edition."),
    sql_version=(TEXT_OR_NULL, "The SQL Server version."),
    cores=(_NUMBER, "CPU cores the instance may use."),
    user_databases=(_NUMBER, "User databases of the instance."),
    recommended_target=(
        TEXT_OR_NULL,
        "AzureSqlDatabase, AzureSqlManagedInstance, AzureSqlVirtualMachine or AzureVirtualMachine.",
    ),
    readiness=(TEXT_OR_NULL, "Azure's readiness, for example SuitableForSqlMI."),
    monthly_compute_cost=(_NUMBER, "Monthly compute cost on the recommended target."),
    monthly_storage_cost=(_NUMBER, "Monthly storage cost on the recommended target."),
    confidence_rating_percent=(_NUMBER, "Azure's confidence in the result."),
)

_WEB_APP: Final[dict[str, Any]] = _fields(
    name=(TEXT_OR_NULL, "Azure's name of the assessed web app."),
    display_name=(TEXT_OR_NULL, "The web app name people see."),
    type=(TEXT_OR_NULL, "IIS or Tomcat."),
    web_server=(TEXT_OR_NULL, "The web server it runs on."),
    machine_name=(TEXT_OR_NULL, "The machine it runs on."),
    readiness=(TEXT_OR_NULL, "Ready, ReadyWithConditions, NotReady or Unknown."),
    failed_checks=("array", "The names of Azure's checks that failed."),
    cluster=(TEXT_OR_NULL, "The recommended AKS cluster."),
    node_pool=(TEXT_OR_NULL, "The recommended node pool."),
    node_size=(TEXT_OR_NULL, "The VM size of that node pool."),
    monthly_cost=(_NUMBER, "Approximate monthly cost."),
)

_SQL_SUMMARY: Final[dict[str, Any]] = _fields(
    machine_count=(_NUMBER, "Machines in the assessment."),
    instance_count=(_NUMBER, "SQL Server instances in the assessment."),
    database_count=(_NUMBER, "Databases in the assessment."),
    targets=(
        "object",
        "Per target (recommended is Azure's mix): readiness_summary and the monthly compute, "
        "storage, license and security cost.",
    ),
)

_AKS_SUMMARY: Final[dict[str, Any]] = _fields(
    machine_count=(_NUMBER, "Machines in the assessment."),
    web_server_count=(_NUMBER, "Web servers in the assessment."),
    web_app_count=(_NUMBER, "Web apps in the assessment."),
    readiness_per_target=("object", "Web apps per readiness, for each target."),
    monthly_cost=(_NUMBER, "Total monthly cost."),
    monthly_compute_cost=(_NUMBER, "Monthly compute cost."),
    monthly_storage_cost=(_NUMBER, "Monthly storage cost."),
)

_CLUSTERS: Final[dict[str, Any]] = {
    "type": "object",
    "description": "The AKS clusters Azure recommends.",
    "properties": _fields(
        count=(["integer", "null"], "How many clusters; null when they were not read."),
        items=("array", "Per cluster: name, region, pod_count, monthly_cost and node_pools."),
    ),
}


def _create_response(row: dict[str, Any]) -> dict[str, Any]:
    properties = ASSESSMENT_CREATE_RESPONSE["properties"]
    assessment = {**properties["assessment"], "properties": row}
    return {
        **ASSESSMENT_CREATE_RESPONSE,
        "properties": {**properties, "assessment": assessment},
    }


def _show_response(
    row: dict[str, Any], assessment: dict[str, Any], **blocks: dict[str, Any]
) -> dict[str, Any]:
    schema = _list_response(
        row,
        assessment={
            "type": "object",
            "description": "The assessment, with the settings its numbers depend on.",
            "properties": assessment,
        },
        **blocks,
    )
    flags = _fields(
        done=("boolean", "True when Azure has computed the assessment."),
        failed=("boolean", "True when Azure will not compute it (Invalid or Deleted)."),
    )
    return {**schema, "properties": {**flags, **schema["properties"]}}


def _summary_block(fields: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": ["object", "null"],
        "description": "Azure's totals. Null when they were not read; omissions says why.",
        "properties": fields,
    }


# ----------------------------------------------------------------------
# Guidance for the AI
# ----------------------------------------------------------------------


def _create_guidance(when: str, needs: str, read_op: str) -> dict[str, Any]:
    return {
        "when_to_call": when,
        "preconditions": (
            f"{_GROUP_PRECONDITIONS} The group must exist and hold machines. {needs} An "
            "assessment of this name must not exist with other settings: MEHO refuses to "
            "change one."
        ),
        "output_shape": (
            "{state, done, failed, status, machine_count, readiness_summary, assessment, "
            f"operation, poll_error}}. state is created or existing. {_TREAT_AS_DATA}"
        ),
        "next_step": (
            f"When done is true, read the results with {read_op}. If failed is true, Azure "
            "will not compute the assessment: tell the person and do not quote its numbers. "
            f"If done and failed are both false, wait and call {read_op}: do not send the "
            "call again."
        ),
    }


def _show_guidance(when: str, shape: str, more: str, **blocks: list[str]) -> dict[str, Any]:
    return {
        "when_to_call": when,
        "output_shape": (
            f"{{done, failed, assessment, {shape}, truncated, omissions: {{count, items}}}}. "
            f"Costs are monthly, in assessment.currency. {_TREAT_AS_DATA}"
        ),
        "next_step": (
            "If done is false, the numbers are not final: do not quote them. If failed is "
            "true, Azure will not compute the assessment. If truncated is true, read "
            f"omissions: something is missing. {more} Say the sizing, region and currency "
            "when you quote a cost."
        ),
        "result_objects": {
            "objects": {
                "omissions": ["count", "items"],
                "assessment": [
                    "name",
                    "status",
                    "sizing_criterion",
                    "region",
                    "currency",
                    "updated",
                ],
                **blocks,
            }
        },
    }


def _show(
    op_id: str,
    handler_attr: str,
    summary: str,
    description: str,
    parameters: dict[str, Any],
    response: dict[str, Any],
    guidance: dict[str, Any],
    tag: str,
) -> AzureTypedOp:
    """One ``safe`` read of an assessment."""
    return AzureTypedOp(
        op_id=op_id,
        handler_attr=handler_attr,
        summary=summary,
        description=description,
        parameter_schema=parameters,
        response_schema=response,
        group_key=GROUP_ASSESSMENT,
        tags=(*_READ_TAGS, "assessment", "cost", tag),
        safety_level="safe",
        requires_approval=False,
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        llm_instructions=guidance,
    )


def _create(
    op_id: str,
    handler_attr: str,
    summary: str,
    path: str,
    parameters: dict[str, Any],
    response: dict[str, Any],
    guidance: dict[str, Any],
    tag: str,
) -> AzureTypedOp:
    """One ``caution`` write that makes an assessment. It waits for approval."""
    return _write(
        op_id,
        handler_attr,
        summary,
        f"Sends PUT .../{path} (Microsoft.Migrate, API version 2024-01-15) with the caller's "
        "name, then reads it until it is computed. An existing assessment with the same "
        "settings is followed, one with other settings is refused. Waits for approval.",
        parameters,
        response,
        guidance,
        "assessment",
        "cost",
        tag,
        effect="change",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        group_key=GROUP_ASSESSMENT,
    )


_GROUP_NAMES: Final[tuple[str, ...]] = ("resource_group", "project", "group", "assessment")

ASSESSMENT_OPS: Final[tuple[AzureTypedOp, ...]] = (
    _create(
        "azure.migrate.avs_assessment.create",
        "migrate_avs_assessment_create",
        "Make an Azure VMware Solution assessment of a group and wait until it is computed.",
        "groups/{group}/avsAssessments/{assessment}",
        _AVS_PARAMS,
        _create_response(_AVS_ROW),
        _create_guidance(
            "Call to price a group of VMware machines for Azure VMware Solution: how many "
            "nodes of which type they need and what that costs.",
            "Name node types that the region offers.",
            "azure.migrate.avs_assessment.show",
        ),
        "avs",
    ),
    _show(
        "azure.migrate.avs_assessment.show",
        "migrate_avs_assessment_show",
        "Read an Azure VMware Solution assessment: nodes, monthly cost, readiness per machine.",
        "Reads GET .../groups/{group}/avsAssessments/{assessment} and .../avsAssessedMachines "
        "(Microsoft.Migrate, API version 2024-01-15) and follows every page. Read-only.",
        _show_params(*_GROUP_NAMES),
        _show_response(_AVS_MACHINE, _AVS_ROW),
        _show_guidance(
            "Call to read what an Azure VMware Solution assessment found: node type and "
            "count, monthly cost, and which machines can move.",
            "value: [{display_name, source, readiness, readiness_explanation, cores, "
            "memory_mb, storage_in_use_gb, ...}]",
            "assessment.nodes and assessment.monthly_cost hold the size and the cost. When "
            "assessment.vcf_byol is true, the VMware license is not in the cost: say so.",
        ),
        "avs",
    ),
    _create(
        "azure.migrate.sql_assessment.create",
        "migrate_sql_assessment_create",
        "Make an Azure SQL assessment of a group and wait until Azure has computed it.",
        "groups/{group}/sqlAssessments/{assessment}",
        _SQL_PARAMS,
        _create_response(_SQL_ROW),
        _create_guidance(
            "Call to find the best and cheapest Azure target for the SQL Server instances of "
            "a group: Azure SQL Database, Azure SQL Managed Instance or a VM.",
            _APPLIANCE_ONLY.format(what="SQL Server"),
            "azure.migrate.sql_assessment.show",
        ),
        "sql",
    ),
    _show(
        "azure.migrate.sql_assessment.show",
        "migrate_sql_assessment_show",
        "Read an Azure SQL assessment: totals per target and the advice per SQL instance.",
        "Reads GET .../groups/{group}/sqlAssessments/{assessment}, .../summaries and "
        ".../assessedSqlInstances (Microsoft.Migrate, API version 2024-01-15) and follows "
        "every page. Read-only.",
        _show_params(*_GROUP_NAMES),
        _show_response(_SQL_INSTANCE, _SQL_ROW, summary=_summary_block(_SQL_SUMMARY)),
        _show_guidance(
            "Call to read what an Azure SQL assessment found: the cost and readiness per "
            "Azure SQL target, and the recommended target of each SQL Server instance.",
            "summary: {machine_count, instance_count, database_count, targets}, value: "
            "[{instance_name, machine_name, recommended_target, readiness, "
            "monthly_compute_cost, monthly_storage_cost, ...}]",
            "summary.targets.recommended is Azure's advice for the whole group; the license "
            "cost is only there, not per instance.",
            summary=["machine_count", "instance_count", "database_count", "targets"],
        ),
        "sql",
    ),
    _create(
        "azure.migrate.aks_assessment.create",
        "migrate_aks_assessment_create",
        "Make an AKS assessment of the web apps of a group and wait until it is computed.",
        "aksAssessments/{assessment}",
        _AKS_PARAMS,
        _create_response(_AKS_ROW),
        _create_guidance(
            "Call to find out whether the web apps (IIS, Tomcat) of a group can run on Azure "
            "Kubernetes Service, on which nodes, and what that costs.",
            _APPLIANCE_ONLY.format(what="web apps"),
            "azure.migrate.aks_assessment.show",
        ),
        "aks",
    ),
    _show(
        "azure.migrate.aks_assessment.show",
        "migrate_aks_assessment_show",
        "Read an AKS assessment: totals, recommended clusters and the readiness per web app.",
        "Reads GET .../aksAssessments/{assessment}, .../summaries, .../clusters and "
        ".../assessedWebApps (Microsoft.Migrate, API version 2024-01-15) and follows every "
        "page. Read-only.",
        _show_params("resource_group", "project", "assessment"),
        _show_response(
            _WEB_APP, _AKS_ROW, summary=_summary_block(_AKS_SUMMARY), clusters=_CLUSTERS
        ),
        _show_guidance(
            "Call to read what an AKS assessment found: the clusters and node pools Azure "
            "recommends, the monthly cost, and which web apps are ready.",
            "summary: {web_app_count, readiness_per_target, monthly_cost, ...}, clusters: "
            "{count, items: [{name, monthly_cost, node_pools}]}, value: [{display_name, "
            "readiness, failed_checks, cluster, node_pool, monthly_cost, ...}]",
            "Report the failed_checks of a web app that is not Ready.",
            summary=["web_app_count", "readiness_per_target", "monthly_cost"],
            clusters=["count", "items"],
        ),
        "aks",
    ),
)


def _connector(ops: MigrateAssessmentOps) -> AzureConnector:
    """The connector the methods run on (always an ``AzureConnector``)."""
    return cast("AzureConnector", ops)


class MigrateAssessmentOps:
    """The Azure VMware Solution, SQL and AKS assessments as methods of ``AzureConnector``.

    :class:`~meho_backplane.connectors.azure.migrate.MigrateOps` has this class
    as a base. Each method is thin: it imports its body and runs it.
    """

    async def migrate_avs_assessment_create(
        self, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
    ) -> dict[str, Any]:
        """``azure.migrate.avs_assessment.create``: make one and follow it."""
        from meho_backplane.connectors.azure.migrate_assessments import (
            avs_assessment_create_impl,
        )

        return await avs_assessment_create_impl(_connector(self), operator, target, params)

    async def migrate_avs_assessment_show(
        self, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
    ) -> dict[str, Any]:
        """``azure.migrate.avs_assessment.show``: read one with its machines."""
        from meho_backplane.connectors.azure.migrate_assessments import (
            avs_assessment_show_impl,
        )

        return await avs_assessment_show_impl(_connector(self), operator, target, params)

    async def migrate_sql_assessment_create(
        self, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
    ) -> dict[str, Any]:
        """``azure.migrate.sql_assessment.create``: make a SQL assessment and follow it."""
        from meho_backplane.connectors.azure.migrate_assessments import (
            sql_assessment_create_impl,
        )

        return await sql_assessment_create_impl(_connector(self), operator, target, params)

    async def migrate_sql_assessment_show(
        self, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
    ) -> dict[str, Any]:
        """``azure.migrate.sql_assessment.show``: read one with its SQL instances."""
        from meho_backplane.connectors.azure.migrate_assessments import (
            sql_assessment_show_impl,
        )

        return await sql_assessment_show_impl(_connector(self), operator, target, params)

    async def migrate_aks_assessment_create(
        self, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
    ) -> dict[str, Any]:
        """``azure.migrate.aks_assessment.create``: make an AKS assessment and follow it."""
        from meho_backplane.connectors.azure.migrate_assessments import (
            aks_assessment_create_impl,
        )

        return await aks_assessment_create_impl(_connector(self), operator, target, params)

    async def migrate_aks_assessment_show(
        self, operator: Operator, target: AzureTargetLike, params: dict[str, Any]
    ) -> dict[str, Any]:
        """``azure.migrate.aks_assessment.show``: read one with its web apps."""
        from meho_backplane.connectors.azure.migrate_assessments import (
            aks_assessment_show_impl,
        )

        return await aks_assessment_show_impl(_connector(self), operator, target, params)
