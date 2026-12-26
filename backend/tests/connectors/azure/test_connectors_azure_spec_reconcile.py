# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Spec path check of the Azure connector.

Every path the Azure connector calls is a ``*_PATH`` constant in
:mod:`meho_backplane.connectors.azure._paths`, next to its API version. This
check fails when one of them is not in Azure's own API description files,
with the same API version.

The files are pinned on the spec shelf in ``azure-arm-2026.10/``: Swagger 2.0
files from ``Azure/azure-rest-api-specs`` (MIT license), one commit, with
their upstream paths kept. The shelf's ``MANIFEST.md`` names the commit and
every file. When the shelf is not set up (``MEHO_CONSUMER_DOCS_ROOT`` unset or
the folder missing) the check skips, like every spec check
(``tests/_spec_shelf.py``).

How paths are compared:

* Swagger 2.0 is not read by MEHO's spec ingest, so this check reads the
  files itself: the keys of ``paths`` and of ``x-ms-paths``. Azure uses
  ``x-ms-paths`` for paths with a fixed query part (for example
  ``/{containerName}?restype=container&comp=list``); the query part is cut
  off, because MEHO sends query values as parameters.
* Parameter names are ignored. Azure names the same parameter differently
  across files (``{subscriptionId}``, ``{resourceGroupName}``, ``{vmName}``
  or ``{name}``), so every ``{...}`` segment compares as ``{}``.
* Case is ignored. Azure Resource Manager treats paths as case-insensitive,
  and the files mix ``resourceGroups`` and ``resourcegroups``.
* The API version is part of the compare. Each spec file serves its
  ``info.version``; a path with a wrong API version fails.

A new ``*_PATH`` constant needs one line in :data:`_DECLARED`; the guard test
below fails until it has one. A red run is the check finding a real problem;
see docs/decisions/spec-reconcile-guards-standard.md.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from meho_backplane.connectors.azure import _paths
from tests._spec_shelf import assert_op_ids_served, require_shelf_spec

_SPEC_DIR = "azure-arm-2026.10"

#: One file the shelf folder must hold. The check reads every ``*.json``
#: file in the folder; this one only proves the folder is there.
_ANCHOR_FILE = (
    "specification/resources/resource-manager/Microsoft.Resources/"
    "subscriptions/stable/2022-12-01/subscriptions.json"
)

#: The HTTP verbs of a Swagger 2.0 path item. Other keys (``parameters``,
#: ``x-ms-...``) are not operations.
_SWAGGER2_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch"})

#: Per path constant: the HTTP method(s) the connector sends and the name of
#: the API version constant it sends with them. A path string carries no
#: method, so it is written here; the guard test keeps this table and the
#: constants in step. Each family adds its lines under its own comment, so two
#: families never add a line at the same place.
_DECLARED: dict[str, tuple[tuple[str, ...], str]] = {
    # account and shared paths
    "SUBSCRIPTION_PATH": (("GET",), "SUBSCRIPTIONS_API_VERSION"),
    "LOCATIONS_PATH": (("GET",), "SUBSCRIPTIONS_API_VERSION"),
    "RESOURCE_GRAPH_PATH": (("POST",), "RESOURCE_GRAPH_API_VERSION"),
    # aks (Task #5087)
    "AKS_CLUSTERS_PATH": (("GET",), "AKS_API_VERSION"),
    "AKS_CLUSTER_PATH": (("GET",), "AKS_API_VERSION"),
    "AKS_UPGRADE_PROFILE_PATH": (("GET",), "AKS_API_VERSION"),
    "AKS_NODE_POOLS_PATH": (("GET",), "AKS_API_VERSION"),
    "AKS_KUBERNETES_VERSIONS_PATH": (("GET",), "AKS_API_VERSION"),
    # arc (Task #5084)
    "ARC_MACHINES_PATH": (("GET",), "ARC_API_VERSION"),
    "ARC_MACHINE_PATH": (("GET",), "ARC_API_VERSION"),
    "ARC_ASSESS_PATCHES_PATH": (("POST",), "ARC_API_VERSION"),
    "VM_ASSESS_PATCHES_PATH": (("POST",), "VM_ASSESS_API_VERSION"),
    # automation (Task #5092)
    "AUTOMATION_ACCOUNTS_PATH": (("GET",), "AUTOMATION_API_VERSION"),
    "AUTOMATION_RUNBOOKS_PATH": (("GET",), "AUTOMATION_API_VERSION"),
    "AUTOMATION_JOBS_PATH": (("GET",), "AUTOMATION_API_VERSION"),
    "AUTOMATION_SCHEDULES_PATH": (("GET",), "AUTOMATION_API_VERSION"),
    "AUTOMATION_JOB_SCHEDULES_PATH": (("GET",), "AUTOMATION_API_VERSION"),
    # avs (Task #5091)
    "AVS_PRIVATE_CLOUDS_PATH": (("GET",), "AVS_API_VERSION"),
    "AVS_CLUSTERS_PATH": (("GET",), "AVS_API_VERSION"),
    "AVS_HOSTS_PATH": (("GET",), "AVS_API_VERSION"),
    "AVS_QUOTA_PATH": (("POST",), "AVS_API_VERSION"),
    # compute (Task #5083)
    "VIRTUAL_MACHINES_PATH": (("GET",), "COMPUTE_API_VERSION"),
    "RESOURCE_GROUP_VIRTUAL_MACHINES_PATH": (("GET",), "COMPUTE_API_VERSION"),
    "VIRTUAL_MACHINE_PATH": (("GET",), "COMPUTE_API_VERSION"),
    "IMAGES_PATH": (("GET",), "COMPUTE_API_VERSION"),
    "RESOURCE_GROUP_IMAGES_PATH": (("GET",), "COMPUTE_API_VERSION"),
    "SCALE_SETS_PATH": (("GET",), "COMPUTE_API_VERSION"),
    "RESOURCE_GROUP_SCALE_SETS_PATH": (("GET",), "COMPUTE_API_VERSION"),
    "DISKS_PATH": (("GET",), "DISKS_API_VERSION"),
    "RESOURCE_GROUP_DISKS_PATH": (("GET",), "DISKS_API_VERSION"),
    "COMPUTE_SKUS_PATH": (("GET",), "COMPUTE_SKUS_API_VERSION"),
    # cost (Task #5088)
    "COST_QUERY_PATH": (("POST",), "COST_MANAGEMENT_API_VERSION"),
    "COST_FORECAST_PATH": (("POST",), "COST_MANAGEMENT_API_VERSION"),
    "BUDGETS_PATH": (("GET",), "CONSUMPTION_API_VERSION"),
    "ADVISOR_RECOMMENDATIONS_PATH": (("GET",), "ADVISOR_API_VERSION"),
    # dns (Task #5368)
    "DNS_ZONES_PATH": (("GET",), "DNS_API_VERSION"),
    "DNS_RECORD_SETS_PATH": (("GET",), "DNS_API_VERSION"),
    "DNS_RECORD_SET_PATH": (("GET", "PUT", "DELETE"), "DNS_API_VERSION"),
    # inventory (Task #5082)
    "SUBSCRIPTIONS_PATH": (("GET",), "SUBSCRIPTIONS_API_VERSION"),
    "RESOURCE_GROUPS_PATH": (("GET",), "RESOURCES_API_VERSION"),
    "RESOURCES_PATH": (("GET",), "RESOURCES_API_VERSION"),
    "RESOURCE_GROUP_RESOURCES_PATH": (("GET",), "RESOURCES_API_VERSION"),
    "TAG_NAMES_PATH": (("GET",), "RESOURCES_API_VERSION"),
    "TAGS_AT_SCOPE_PATH": (("GET", "PATCH"), "RESOURCES_API_VERSION"),
    "LOCKS_PATH": (("GET",), "LOCKS_API_VERSION"),
    # migrate (Task #5093)
    "MIGRATE_PROJECTS_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "MIGRATE_MACHINES_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "MIGRATE_GROUPS_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "MIGRATE_ASSESSMENTS_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "MIGRATE_ASSESSMENT_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "MIGRATE_ASSESSED_MACHINES_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "OFFAZURE_VMWARE_SITES_PATH": (("GET",), "OFFAZURE_API_VERSION"),
    "OFFAZURE_HYPERV_SITES_PATH": (("GET",), "OFFAZURE_API_VERSION"),
    "OFFAZURE_SERVER_SITES_PATH": (("GET",), "OFFAZURE_API_VERSION"),
    "OFFAZURE_IMPORT_SITES_PATH": (("GET",), "OFFAZURE_API_VERSION"),
    "OFFAZURE_MASTER_SITES_PATH": (("GET",), "OFFAZURE_API_VERSION"),
    # migrate assessments of other kinds
    "MIGRATE_AVS_ASSESSMENT_PATH": (("GET", "PUT"), "MIGRATE_API_VERSION"),
    "MIGRATE_AVS_MACHINES_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "MIGRATE_SQL_ASSESSMENT_PATH": (("GET", "PUT"), "MIGRATE_API_VERSION"),
    "MIGRATE_SQL_SUMMARIES_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "MIGRATE_SQL_INSTANCES_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "MIGRATE_AKS_ASSESSMENT_PATH": (("GET", "PUT"), "MIGRATE_API_VERSION"),
    "MIGRATE_AKS_SUMMARIES_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "MIGRATE_AKS_CLUSTERS_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "MIGRATE_AKS_WEB_APPS_PATH": (("GET",), "MIGRATE_API_VERSION"),
    # migrate writes (Task #5094)
    "MIGRATE_PROJECT_PATH": (("GET",), "MIGRATE_API_VERSION"),
    "MIGRATE_IMPORT_COLLECTOR_PATH": (("PUT",), "MIGRATE_API_VERSION"),
    "MIGRATE_GROUP_PATH": (("GET", "PUT"), "MIGRATE_API_VERSION"),
    "MIGRATE_GROUP_UPDATE_MACHINES_PATH": (("POST",), "MIGRATE_API_VERSION"),
    "MIGRATE_ASSESSMENT_WRITE_PATH": (("PUT",), "MIGRATE_API_VERSION"),
    "OFFAZURE_IMPORT_SITE_PATH": (("GET", "PUT", "PATCH"), "OFFAZURE_API_VERSION"),
    "OFFAZURE_IMPORT_URI_PATH": (("POST",), "OFFAZURE_API_VERSION"),
    "OFFAZURE_IMPORT_JOBS_PATH": (("GET",), "OFFAZURE_API_VERSION"),
    "OFFAZURE_IMPORT_JOB_PATH": (("GET",), "OFFAZURE_API_VERSION"),
    # monitor (Task #5090)
    "METRICS_PATH": (("GET",), "METRICS_API_VERSION"),
    "METRICS_BATCH_PATH": (("POST",), "METRICS_BATCH_API_VERSION"),
    # network (Task #5085)
    "VIRTUAL_NETWORKS_PATH": (("GET",), "NETWORK_API_VERSION"),
    "VIRTUAL_NETWORK_PATH": (("GET",), "NETWORK_API_VERSION"),
    "NETWORK_SECURITY_GROUPS_PATH": (("GET",), "NETWORK_API_VERSION"),
    "NETWORK_SECURITY_GROUP_PATH": (("GET",), "NETWORK_API_VERSION"),
    "LOAD_BALANCERS_PATH": (("GET",), "NETWORK_API_VERSION"),
    "PUBLIC_IP_ADDRESSES_PATH": (("GET",), "NETWORK_API_VERSION"),
    "VIRTUAL_NETWORK_GATEWAYS_PATH": (("GET",), "NETWORK_API_VERSION"),
    "EXPRESS_ROUTE_CIRCUITS_PATH": (("GET",), "NETWORK_API_VERSION"),
    "ROUTE_TABLES_PATH": (("GET",), "NETWORK_API_VERSION"),
    "PRIVATE_DNS_ZONES_PATH": (("GET",), "PRIVATE_DNS_API_VERSION"),
    # security (Task #5089)
    "SECURE_SCORES_PATH": (("GET",), "SECURE_SCORE_API_VERSION"),
    "SECURE_SCORE_CONTROLS_PATH": (("GET",), "SECURE_SCORE_API_VERSION"),
    "SECURITY_ASSESSMENTS_PATH": (("GET",), "SECURITY_ASSESSMENTS_API_VERSION"),
    "SECURITY_ASSESSMENT_METADATA_PATH": (("GET",), "SECURITY_ASSESSMENT_METADATA_API_VERSION"),
    "SECURITY_ALERTS_PATH": (("GET",), "SECURITY_ALERTS_API_VERSION"),
    "DEFENDER_PLANS_PATH": (("GET",), "DEFENDER_PLANS_API_VERSION"),
    "POLICY_STATES_SUMMARY_PATH": (("POST",), "POLICY_INSIGHTS_API_VERSION"),
    "POLICY_ASSIGNMENTS_PATH": (("GET",), "POLICY_ASSIGNMENTS_API_VERSION"),
    "ROLE_ASSIGNMENTS_PATH": (("GET",), "AUTHORIZATION_API_VERSION"),
    "ROLE_ASSIGNMENT_PATH": (("PUT", "DELETE"), "AUTHORIZATION_API_VERSION"),
    "ROLE_DEFINITIONS_PATH": (("GET",), "AUTHORIZATION_API_VERSION"),
    "ACTIVITY_LOG_PATH": (("GET",), "ACTIVITY_LOG_API_VERSION"),
    # storage (Task #5086)
    "STORAGE_ACCOUNTS_PATH": (("GET",), "STORAGE_API_VERSION"),
    "BLOB_CONTAINERS_PATH": (("GET",), "STORAGE_API_VERSION"),
    # Data-plane paths, relative to the account's blob host. The check cuts the
    # fixed query part, so List Blobs compares as GET /{container}.
    "BLOB_LIST_PATH": (("GET",), "BLOB_API_VERSION"),
    "BLOB_PATH": (("GET", "HEAD"), "BLOB_API_VERSION"),
    "USER_DELEGATION_KEY_PATH": (("POST",), "BLOB_API_VERSION"),
}

#: Paths whose Azure spec file is not on the shelf yet. The public DNS file
#: (``specification/dns/resource-manager/Microsoft.Network/dns/stable/2018-05-01/dns.json``
#: in Azure/azure-rest-api-specs, MIT license) has to be added to the shelf repo
#: and to its MANIFEST.md first. Until then the paths below are checked against
#: Microsoft's published reference pages only (Task #5368). The check after the
#: served compare fails the day the shelf serves them, so this list cannot go
#: stale.
_NOT_SHELVED_YET: tuple[str, ...] = ("/microsoft.network/dnszones",)

_PARAMETER = re.compile(r"\{[^}]*\}")


def _normalise(path: str) -> str:
    """Cut the query part, blank every parameter name, and lower-case the path."""
    return _PARAMETER.sub("{}", path.partition("?")[0]).lower()


def _key(method: str, path: str, api_version: str) -> str:
    return f"{method.upper()}:{_normalise(path)}@{api_version}"


def _path_constants() -> dict[str, str]:
    """The ``*_PATH`` constants of the Azure ``_paths`` module, by name."""
    return {
        name: value
        for name, value in vars(_paths).items()
        if name.endswith("_PATH") and isinstance(value, str) and value.startswith("/")
    }


def _is_not_shelved_yet(key: str) -> bool:
    return any(part in key for part in _NOT_SHELVED_YET)


def _declared_op_ids() -> set[str]:
    """Every ``METHOD:/path@api-version`` the Azure connector sends."""
    constants = _path_constants()
    return {
        _key(method, constants[name], getattr(_paths, version_name))
        for name, (methods, version_name) in _DECLARED.items()
        for method in methods
    }


def _served_op_ids(spec_dir: Path) -> set[str]:
    """Every ``METHOD:/path@api-version`` the pinned Swagger 2.0 files describe.

    A file that is not Swagger 2.0, has no ``info.version`` or has no paths
    fails the check, so a changed shelf layout cannot make the check pass
    without comparing anything.
    """
    served: set[str] = set()
    files = sorted(spec_dir.rglob("*.json"))
    if not files:
        raise AssertionError(f"{_SPEC_DIR}: no spec file found under {spec_dir}")
    for spec_file in files:
        document = json.loads(spec_file.read_text(encoding="utf-8-sig"))
        label = spec_file.relative_to(spec_dir)
        if not isinstance(document, dict) or str(document.get("swagger")) != "2.0":
            raise AssertionError(f"{_SPEC_DIR}/{label}: not a Swagger 2.0 file")
        version = (document.get("info") or {}).get("version")
        if not isinstance(version, str) or not version:
            raise AssertionError(f"{_SPEC_DIR}/{label}: no info.version")
        items = {**(document.get("paths") or {}), **(document.get("x-ms-paths") or {})}
        if not items:
            raise AssertionError(f"{_SPEC_DIR}/{label}: no paths")
        served.update(
            _key(method, path, version)
            for path, item in items.items()
            for method in item
            if method.lower() in _SWAGGER2_METHODS
        )
    return served


def test_every_path_constant_has_a_method_and_an_api_version() -> None:
    """A new ``*_PATH`` constant must get a line in :data:`_DECLARED`."""
    assert sorted(_path_constants()) == sorted(_DECLARED)
    for _methods, version_name in _DECLARED.values():
        assert isinstance(getattr(_paths, version_name, None), str), version_name


def test_the_checked_paths_are_pinned() -> None:
    """The list of checked paths, so a change to it is always on purpose.

    The list has one block per family, like the ``_DECLARED`` table. A line
    that starts with ``"# "`` starts a block: it names the family and holds no
    path. Each family adds its paths under its own line, so two families never
    add a line at the same place, even when their paths come from the same spec
    file. Inside each block the paths are sorted.
    """
    pinned = [
        "# account and shared paths",
        "GET:/subscriptions/{}/locations@2022-12-01",
        "GET:/subscriptions/{}@2022-12-01",
        "POST:/providers/microsoft.resourcegraph/resources@2024-04-01",
        "# aks (Task #5087)",
        "GET:/subscriptions/{}/providers/microsoft.containerservice/locations/{}/kubernetesversions@2026-08-01",
        "GET:/subscriptions/{}/providers/microsoft.containerservice/managedclusters@2026-08-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.containerservice/managedclusters/{}/agentpools@2026-08-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.containerservice/managedclusters/{}/upgradeprofiles/default@2026-08-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.containerservice/managedclusters/{}@2026-08-01",
        "# arc (Task #5084)",
        "GET:/subscriptions/{}/providers/microsoft.hybridcompute/machines@2026-09-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.hybridcompute/machines/{}@2026-09-01",
        "POST:/subscriptions/{}/resourcegroups/{}/providers/microsoft.compute/virtualmachines/{}/assesspatches@2026-04-01",
        "POST:/subscriptions/{}/resourcegroups/{}/providers/microsoft.hybridcompute/machines/{}/assesspatches@2026-09-01",
        "# automation (Task #5092)",
        "GET:/subscriptions/{}/providers/microsoft.automation/automationaccounts@2024-10-23",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.automation/automationaccounts/{}/jobs@2024-10-23",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.automation/automationaccounts/{}/jobschedules@2024-10-23",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.automation/automationaccounts/{}/runbooks@2024-10-23",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.automation/automationaccounts/{}/schedules@2024-10-23",
        "# avs (Task #5091)",
        "GET:/subscriptions/{}/providers/microsoft.avs/privateclouds@2026-03-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.avs/privateclouds/{}/clusters/{}/hosts@2026-03-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.avs/privateclouds/{}/clusters@2026-03-01",
        "POST:/subscriptions/{}/providers/microsoft.avs/locations/{}/checkquotaavailability@2026-03-01",
        "# compute (Task #5083)",
        "GET:/subscriptions/{}/providers/microsoft.compute/disks@2026-03-02",
        "GET:/subscriptions/{}/providers/microsoft.compute/images@2026-04-01",
        "GET:/subscriptions/{}/providers/microsoft.compute/skus@2021-07-01",
        "GET:/subscriptions/{}/providers/microsoft.compute/virtualmachines@2026-04-01",
        "GET:/subscriptions/{}/providers/microsoft.compute/virtualmachinescalesets@2026-04-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.compute/disks@2026-03-02",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.compute/images@2026-04-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.compute/virtualmachines/{}@2026-04-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.compute/virtualmachines@2026-04-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.compute/virtualmachinescalesets@2026-04-01",
        "# cost (Task #5088)",
        "GET:/subscriptions/{}/providers/microsoft.advisor/recommendations@2026-10-01",
        "GET:/{}/providers/microsoft.consumption/budgets@2026-06-01",
        "POST:/{}/providers/microsoft.costmanagement/forecast@2026-06-01",
        "POST:/{}/providers/microsoft.costmanagement/query@2026-06-01",
        "# dns (Task #5368)",
        "DELETE:/subscriptions/{}/resourcegroups/{}/providers/microsoft.network/dnszones/{}/{}/{}@2018-05-01",
        "GET:/subscriptions/{}/providers/microsoft.network/dnszones@2018-05-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.network/dnszones/{}/recordsets@2018-05-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.network/dnszones/{}/{}/{}@2018-05-01",
        "PUT:/subscriptions/{}/resourcegroups/{}/providers/microsoft.network/dnszones/{}/{}/{}@2018-05-01",
        "# inventory (Task #5082)",
        "GET:/subscriptions/{}/providers/microsoft.authorization/locks@2020-05-01",
        "GET:/subscriptions/{}/resourcegroups/{}/resources@2021-04-01",
        "GET:/subscriptions/{}/resourcegroups@2021-04-01",
        "GET:/subscriptions/{}/resources@2021-04-01",
        "GET:/subscriptions/{}/tagnames@2021-04-01",
        "GET:/subscriptions@2022-12-01",
        "GET:/{}/providers/microsoft.resources/tags/default@2021-04-01",
        "PATCH:/{}/providers/microsoft.resources/tags/default@2021-04-01",
        "# migrate (Task #5093)",
        "GET:/subscriptions/{}/providers/microsoft.migrate/assessmentprojects@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/assessments/{}/assessedmachines@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/assessments/{}@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/assessments@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/machines@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.offazure/"
        + "hypervsites@2023-06-06",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.offazure/"
        + "importsites@2023-06-06",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.offazure/"
        + "mastersites@2023-06-06",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.offazure/"
        + "serversites@2023-06-06",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.offazure/"
        + "vmwaresites@2023-06-06",
        "# migrate assessments of other kinds",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/aksassessments/{}/assessedwebapps@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/aksassessments/{}/clusters@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/aksassessments/{}/summaries@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/aksassessments/{}@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/avsassessments/{}/avsassessedmachines@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/avsassessments/{}@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/sqlassessments/{}/assessedsqlinstances@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/sqlassessments/{}/summaries@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/sqlassessments/{}@2024-01-15",
        "PUT:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/aksassessments/{}@2024-01-15",
        "PUT:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/avsassessments/{}@2024-01-15",
        "PUT:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/sqlassessments/{}@2024-01-15",
        "# migrate writes (Task #5094)",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}@2024-01-15",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.offazure/"
        + "importsites/{}/importjobs/{}@2023-06-06",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.offazure/"
        + "importsites/{}/importjobs@2023-06-06",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.offazure/"
        + "importsites/{}@2023-06-06",
        "PATCH:/subscriptions/{}/resourcegroups/{}/providers/microsoft.offazure/"
        + "importsites/{}@2023-06-06",
        "POST:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/updatemachines@2024-01-15",
        "POST:/subscriptions/{}/resourcegroups/{}/providers/microsoft.offazure/"
        + "importsites/{}/importuri@2023-06-06",
        "PUT:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}/assessments/{}@2024-01-15",
        "PUT:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/groups/{}@2024-01-15",
        "PUT:/subscriptions/{}/resourcegroups/{}/providers/microsoft.migrate/"
        + "assessmentprojects/{}/importcollectors/{}@2024-01-15",
        "PUT:/subscriptions/{}/resourcegroups/{}/providers/microsoft.offazure/"
        + "importsites/{}@2023-06-06",
        "# monitor (Task #5090)",
        "GET:/{}/providers/microsoft.insights/metrics@2023-10-01",
        "POST:/subscriptions/{}/metrics:getbatch@2024-02-01",
        "# network (Task #5085)",
        "GET:/subscriptions/{}/providers/microsoft.network/expressroutecircuits@2026-01-01",
        "GET:/subscriptions/{}/providers/microsoft.network/loadbalancers@2026-01-01",
        "GET:/subscriptions/{}/providers/microsoft.network/networksecuritygroups@2026-01-01",
        "GET:/subscriptions/{}/providers/microsoft.network/privatednszones@2024-06-01",
        "GET:/subscriptions/{}/providers/microsoft.network/publicipaddresses@2026-01-01",
        "GET:/subscriptions/{}/providers/microsoft.network/routetables@2026-01-01",
        "GET:/subscriptions/{}/providers/microsoft.network/virtualnetworks@2026-01-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.network/networksecuritygroups/{}@2026-01-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.network/virtualnetworkgateways@2026-01-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.network/virtualnetworks/{}@2026-01-01",
        "# security (Task #5089)",
        "DELETE:/{}/providers/microsoft.authorization/roleassignments/{}@2022-04-01",
        "GET:/subscriptions/{}/providers/microsoft.authorization/policyassignments@2026-07-01",
        "GET:/subscriptions/{}/providers/microsoft.insights/eventtypes/management/values@2015-04-01",
        "GET:/subscriptions/{}/providers/microsoft.security/alerts@2022-01-01",
        "GET:/subscriptions/{}/providers/microsoft.security/assessmentmetadata@2025-05-04",
        "GET:/subscriptions/{}/providers/microsoft.security/securescorecontrols@2020-01-01",
        "GET:/subscriptions/{}/providers/microsoft.security/securescores@2020-01-01",
        "GET:/{}/providers/microsoft.authorization/roleassignments@2022-04-01",
        "GET:/{}/providers/microsoft.authorization/roledefinitions@2022-04-01",
        "GET:/{}/providers/microsoft.security/assessments@2020-01-01",
        "GET:/{}/providers/microsoft.security/pricings@2024-01-01",
        "POST:/subscriptions/{}/providers/microsoft.policyinsights/policystates/{}/summarize@2024-10-01",
        "PUT:/{}/providers/microsoft.authorization/roleassignments/{}@2022-04-01",
        "# storage (Task #5086)",
        "GET:/subscriptions/{}/providers/microsoft.storage/storageaccounts@2026-09-01",
        "GET:/subscriptions/{}/resourcegroups/{}/providers/microsoft.storage/storageaccounts/{}/blobservices/default/containers@2026-09-01",
        "GET:/{}/{}@2026-10-06",
        "GET:/{}@2026-10-06",
        "HEAD:/{}/{}@2026-10-06",
        "POST:/@2026-10-06",
    ]
    blocks: list[tuple[str, list[str]]] = []
    for line in pinned:
        if line.startswith("# "):
            blocks.append((line, []))
        else:
            assert blocks, f"{line!r} is above the first block line"
            blocks[-1][1].append(line)
    names = [name for name, _ in blocks]
    assert len(names) == len(set(names)), f"a block line is there twice: {names}"
    for name, block in blocks:
        assert ":/" not in name, f"{name!r} starts a block, so it must not hold a path"
        assert block == sorted(block), f"the paths under {name!r} are not sorted"
    checked = [path for _, block in blocks for path in block]
    assert sorted(checked) == sorted(_declared_op_ids())


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/subscriptions/{subscriptionId}/resourcegroups", "/subscriptions/{}/resourcegroups"),
        ("/subscriptions/{subscription_id}/resourceGroups", "/subscriptions/{}/resourcegroups"),
        ("/{containerName}?restype=container&comp=list", "/{}"),
    ],
)
def test_paths_compare_without_parameter_names_case_or_query(raw: str, expected: str) -> None:
    assert _normalise(raw) == expected


def test_every_path_is_in_the_pinned_azure_spec_files() -> None:
    """Every Azure path, with its API version, is in the pinned spec files."""
    anchor = require_shelf_spec(_SPEC_DIR, _ANCHOR_FILE)
    spec_dir = anchor.parents[len(Path(_ANCHOR_FILE).parts) - 1]
    served = _served_op_ids(spec_dir)
    declared = _declared_op_ids()
    assert_op_ids_served(
        {key for key in declared if not _is_not_shelved_yet(key)},
        served,
        spec_label=f"{_SPEC_DIR} (Azure specs)",
    )
    now_served = sorted(key for key in declared if _is_not_shelved_yet(key) and key in served)
    assert not now_served, (
        "These paths are on the shelf now. Remove them from _NOT_SHELVED_YET (and delete "
        f"this check when the list is empty): {now_served}"
    )
