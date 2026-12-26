# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Bodies of the Azure Migrate group and assessment writes (group ``migrate``).

Each ``*_impl`` function is the body behind a thin method of
:class:`~meho_backplane.connectors.azure.migrate_write_ops.MigrateWriteOps`.
Every operation here starts work on the customer's side, so every one of them
waits for a person's approval.

* :func:`group_create_impl` makes a group of machines (a ``PUT`` with the
  caller's name) and can add machines to it.
* :func:`group_update_impl` adds machines to a group and takes machines out.
* :func:`assessment_create_impl` makes an Azure VM assessment (a ``PUT`` with
  the caller's name) and follows it until Azure has computed it.

A retry never makes a second group or assessment: the name is the caller's, so
the same call sends the same ``PUT``. An assessment that already exists with
other settings is refused, not changed.

Once a write has been sent, a later read that fails does not hide it: the
result says the write was sent and what was not read (``poll_error``).

The shared helpers (:func:`arm_write`, :func:`poll_until`) are also used by
:mod:`meho_backplane.connectors.azure.migrate_import`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import httpx

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors._shared.vcf_auth import ConnectorAuthError
from meho_backplane.connectors.adapters.http import json_payload_or_empty
from meho_backplane.connectors.azure._errors import (
    AzureApiError,
    AzureConflictError,
    AzureNotFoundError,
    AzureRequestError,
    AzureUrlRefusedError,
    clean_azure_text,
)
from meho_backplane.connectors.azure._http import retry_after_seconds, send
from meho_backplane.connectors.azure._paths import (
    MIGRATE_API_VERSION,
    MIGRATE_ASSESSMENT_WRITE_PATH,
    MIGRATE_GROUP_PATH,
    MIGRATE_GROUP_UPDATE_MACHINES_PATH,
)
from meho_backplane.connectors.azure._polling import (
    DEFAULT_POLL_SECONDS,
    DEFAULT_WAIT_SECONDS,
    operation_reference,
    wait_for_operation,
)
from meho_backplane.connectors.azure.migrate_rows import (
    assessment_row,
    group_row,
    is_migrate_name,
    migrate_name_param,
    project_params,
)
from meho_backplane.connectors.azure.session import AzureTargetLike, resolve_target_config
from meho_backplane.db.advisory import advisory_lock

if TYPE_CHECKING:
    from meho_backplane.connectors.azure.connector import AzureConnector

__all__ = [
    "ASSESSMENT_COMPUTED_STATUSES",
    "ASSESSMENT_FAILED_STATUSES",
    "MAX_MACHINES_PER_CALL",
    "POLL_ERRORS",
    "WriteOutcome",
    "arm_write",
    "assessment_body",
    "assessment_create_impl",
    "create_and_follow",
    "group_create_impl",
    "group_update_impl",
    "lock_key",
    "poll_error_text",
    "poll_until",
    "provisioning_state",
    "status_in",
    "wait_until_provisioned",
]

#: Most machines one group call names. Longer lists are split by the caller.
MAX_MACHINES_PER_CALL: Final[int] = 1000

#: Azure's assessment statuses of a computed assessment. OutOfSync and OutDated
#: mean it was computed, but its group or Azure's prices changed since.
ASSESSMENT_COMPUTED_STATUSES: Final[frozenset[str]] = frozenset(
    {"completed", "outofsync", "outdated"}
)

#: Azure's assessment statuses after which it will never be computed.
ASSESSMENT_FAILED_STATUSES: Final[frozenset[str]] = frozenset({"invalid", "deleted"})

#: How long a call waits for another MEHO call that makes the same assessment.
_ASSESSMENT_LOCK_WAIT_SECONDS: Final[float] = 120.0

#: How MEHO's words map to Azure's values.
SIZING_VALUES: Final[Mapping[str, str]] = {
    "as_on_premises": "AsOnPremises",
    "performance": "PerformanceBased",
}
PRICING_VALUES: Final[Mapping[str, str]] = {
    "pay_as_you_go": "None",
    "reserved_1_year": "RI1Year",
    "reserved_3_year": "RI3Year",
}

#: Azure's offer code for pay-as-you-go prices.
_PAY_AS_YOU_GO_OFFER: Final[str] = "MSAZR0003P"

#: Clock and sleep. Tests replace them to move time forward.
_monotonic = time.monotonic
_sleep = asyncio.sleep

#: Errors that end a read after a write was sent. The write is not undone and
#: not hidden: the result names the read that failed.
POLL_ERRORS: Final[tuple[type[Exception], ...]] = (
    AzureApiError,
    AzureNotFoundError,
    AzureUrlRefusedError,
    ConnectorAuthError,
    httpx.HTTPError,
    json.JSONDecodeError,
)

#: Azure's ``provisioningState`` values after which a resource does not change
#: any more (lower case). Any other value means it is still being made.
_PROVISIONING_FAILED: Final[frozenset[str]] = frozenset({"failed", "canceled", "cancelled"})


def lock_key(kind: str, resource_id: str) -> int:
    """The PostgreSQL lock key of one Azure resource (63 bits, like the other lock keys)."""
    digest = hashlib.blake2b(
        f"meho:azure-migrate-{kind}:{resource_id.casefold()}".encode(), digest_size=8
    ).digest()
    return int.from_bytes(digest, "big") & 0x7FFF_FFFF_FFFF_FFFF


def poll_error_text(exc: Exception) -> str:
    """MEHO's own text for a read that failed. A lost connection gets a fixed text."""
    if isinstance(exc, httpx.HTTPError):
        return f"Azure did not answer ({type(exc).__name__})."
    if isinstance(exc, json.JSONDecodeError):
        return "Azure's answer was not JSON."
    return str(clean_azure_text(str(exc)) or type(exc).__name__)


async def poll_until[T](
    read: Callable[[], Awaitable[T]],
    done: Callable[[T], bool],
    *,
    max_seconds: float = DEFAULT_WAIT_SECONDS,
    interval: float = DEFAULT_POLL_SECONDS,
) -> tuple[T, bool]:
    """Call *read* until *done* says yes or *max_seconds* pass.

    Returns the last value and whether it was done. *read* runs at least once.
    A wait that does not fit in the time left is not made.
    """
    started = _monotonic()
    while True:
        value = await read()
        if done(value):
            return value, True
        if _monotonic() - started + interval > max_seconds:
            return value, False
        await _sleep(interval)


@dataclass(frozen=True)
class WriteOutcome:
    """What an Azure write answered.

    ``operation`` is the reference of a long-running operation (to read with
    ``azure.operation.status``), or ``None`` when Azure answered at once.
    ``done`` is false when the operation was still running after MEHO's wait,
    or when its status could not be read (``poll_error`` says why then).
    """

    status_code: int
    body: dict[str, Any]
    operation: dict[str, Any] | None
    done: bool
    poll_error: str | None = None


async def arm_write(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    method: str,
    path: str,
    api_version: str,
    body: dict[str, Any],
    *,
    resource_id: str | None,
    repeatable: bool,
) -> WriteOutcome:
    """Send one write. When Azure starts a long-running operation, wait for it.

    An answer with no link to follow but a ``provisioningState`` that has not
    ended is read again at *resource_id* until it ends: for a ``PUT`` that is
    the written resource, for a ``POST`` such as ``updateMachines`` the
    resource it changes (the group).

    *repeatable* says whether the write may be sent again after a lost answer
    or a 5xx: true for a ``PUT`` (same name, same body, same result), false
    for a ``POST``. A failed operation raises :class:`AzureRequestError` with
    Azure's reason. When Azure accepted the write but its status cannot be
    read, the outcome keeps the operation reference, ``done`` is false and
    ``poll_error`` says what failed: the write is never hidden.
    """
    response = await send(
        connector,
        target,
        method,
        path,
        operator=operator,
        params={"api-version": api_version},
        json=body,
        repeatable=repeatable,
    )
    payload = json_payload_or_empty(response)
    reference = operation_reference(target, response, resource_id=resource_id)
    if reference is None:
        if provisioning_state(payload) is None or resource_id is None:
            return WriteOutcome(response.status_code, payload, None, True)
        return await wait_until_provisioned(
            connector,
            operator,
            target,
            resource_id,
            api_version,
            payload,
            status_code=response.status_code,
            first_wait=retry_after_seconds(response),
        )
    try:
        state = await wait_for_operation(connector, target, reference, operator=operator)
    except POLL_ERRORS as exc:
        return WriteOutcome(
            response.status_code,
            payload,
            reference.as_dict(),
            False,
            f"Azure accepted the write, but its status could not be read: "
            f"{poll_error_text(exc)} Read it with azure.operation.status.",
        )
    if state["done"] and state["status"] != "Succeeded":
        error = state["error"] or {}
        raise AzureRequestError(
            f"Azure target {target.name!r}: Azure ended the operation with status "
            f"{state['status']}. Read the group or assessment again to see where it stands.",
            http_status=response.status_code,
            azure_error_code=error.get("code"),
            azure_message=error.get("message"),
            remediation="Read the object with its list operation, then try again.",
        )
    return WriteOutcome(response.status_code, payload, state["operation"], bool(state["done"]))


def provisioning_state(payload: object) -> str | None:
    """The ``properties.provisioningState`` of an Azure resource answer, or ``None``."""
    props = payload.get("properties") if isinstance(payload, Mapping) else None
    state = props.get("provisioningState") if isinstance(props, Mapping) else None
    return state if isinstance(state, str) and state else None


def _failed_provisioning(target: AzureTargetLike, payload: object, state: str) -> AzureRequestError:
    """The error for a resource that Azure ended as failed or canceled."""
    error = payload.get("error") if isinstance(payload, Mapping) else None
    code = error.get("code") if isinstance(error, Mapping) else None
    message = error.get("message") if isinstance(error, Mapping) else None
    return AzureRequestError(
        f"Azure target {target.name!r}: Azure ended the resource with state "
        f"{clean_azure_text(state)}. Read it again to see where it stands.",
        http_status=502,
        azure_error_code=code if isinstance(code, str) else None,
        azure_message=clean_azure_text(message),
        remediation="Read the object with its list operation, then try again.",
    )


async def wait_until_provisioned(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    resource_id: str,
    api_version: str,
    payload: dict[str, Any],
    *,
    status_code: int,
    first_wait: float | None,
) -> WriteOutcome:
    """Read a resource until its ``provisioningState`` ends, or MEHO's wait is over.

    For an answer that has no link to follow but whose state has not ended
    (Azure may answer 201 with ``Provisioning`` or ``Running``). *payload* is
    the answer read last. Reads the resource with ``GET``, waits Azure's
    ``Retry-After`` (or :data:`DEFAULT_POLL_SECONDS`) between reads, and
    returns ``done`` true only for ``Succeeded``. ``Failed`` and ``Canceled``
    raise :class:`AzureRequestError`. When the wait is over, or a read fails,
    ``done`` is false and ``poll_error`` says why.
    """
    started = _monotonic()
    wait = first_wait
    while True:
        state = provisioning_state(payload)
        if state is not None and state.casefold() == "succeeded":
            return WriteOutcome(status_code, payload, None, True)
        if state is not None and state.casefold() in _PROVISIONING_FAILED:
            raise _failed_provisioning(target, payload, state)
        interval = wait or DEFAULT_POLL_SECONDS
        if _monotonic() - started + interval > DEFAULT_WAIT_SECONDS:
            return WriteOutcome(
                status_code,
                payload,
                None,
                False,
                "Azure had not finished the resource after MEHO's wait "
                f"(state {clean_azure_text(state) or 'not given'}). Read it again before the "
                "next step.",
            )
        await _sleep(interval)
        try:
            response = await send(
                connector,
                target,
                "GET",
                resource_id,
                operator=operator,
                params={"api-version": api_version},
            )
            payload = json_payload_or_empty(response)
        except POLL_ERRORS as exc:
            return WriteOutcome(
                status_code,
                payload,
                None,
                False,
                f"Azure accepted the write, but the resource could not be read: "
                f"{poll_error_text(exc)} Read it with its list operation.",
            )
        wait = retry_after_seconds(response)


def _subscription(target: AzureTargetLike) -> str:
    return resolve_target_config(target).subscription_id


def _machine_names(value: object, field: str) -> list[str]:
    """The checked machine names of *value*, in order, without repeats."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of machine names.")
    names: list[str] = []
    for item in value:
        if not is_migrate_name(item):
            raise ValueError(
                f"{field} must hold machine names without < > & : ? / # % \\ or control "
                "characters, as azure.migrate.machine.list returns them (name)."
            )
        if item not in names:
            names.append(item)
    if len(names) > MAX_MACHINES_PER_CALL:
        raise ValueError(
            f"{field} names {len(names)} machines. Send at most {MAX_MACHINES_PER_CALL} "
            "in one call and split a longer list over several calls."
        )
    return names


def _paths(target: AzureTargetLike, template: str, names: Mapping[str, str]) -> str:
    return template.format(subscription_id=_subscription(target), **names)


async def _read_group(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    names: Mapping[str, str],
) -> dict[str, Any]:
    path = _paths(target, MIGRATE_GROUP_PATH, names)
    payload = await connector.arm_get(
        target, path, operator=operator, api_version=MIGRATE_API_VERSION
    )
    return group_row(payload)


async def _update_machines(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    names: Mapping[str, str],
    operation_type: str,
    machines: list[str],
) -> dict[str, Any]:
    """Send one ``updateMachines`` call. Adding a machine twice changes nothing."""
    path = _paths(target, MIGRATE_GROUP_UPDATE_MACHINES_PATH, names)
    outcome = await arm_write(
        connector,
        operator,
        target,
        "POST",
        path,
        MIGRATE_API_VERSION,
        {"properties": {"operationType": operation_type, "machines": machines}},
        resource_id=_paths(target, MIGRATE_GROUP_PATH, names),
        # Adding a machine that is in the group, or taking out one that is
        # not, changes nothing, so the call may be sent again.
        repeatable=True,
    )
    return {
        "operation_type": operation_type,
        "machines": len(machines),
        "sent": True,
        "done": outcome.done,
        "operation": outcome.operation,
        "poll_error": outcome.poll_error,
    }


def _not_sent(operation_type: str, machines: list[str]) -> dict[str, Any]:
    """The step that MEHO did not send, because Azure had not finished the step before."""
    return {
        "operation_type": operation_type,
        "machines": len(machines),
        "sent": False,
        "done": False,
        "operation": None,
        "poll_error": None,
    }


def _waiting_text(before: str, after: str) -> str:
    return (
        f"{after} was not sent: Azure had not confirmed that {before} finished after MEHO's "
        "wait. Read the operation of that step with azure.operation.status, or the group with "
        "azure.migrate.group.list when the step has no operation. When it succeeded, send "
        "the same call again."
    )


async def _step(
    step: Awaitable[dict[str, Any]], target: AzureTargetLike, *, done: str
) -> dict[str, Any]:
    """Run a later step of a multi-step write. A failure says which steps already ran."""
    try:
        return await step
    except POLL_ERRORS as exc:
        raise AzureRequestError(
            f"Azure target {target.name!r}: a step failed after an earlier one ran. {done} "
            f"The failed step: {poll_error_text(exc)} Read the group with "
            "azure.migrate.group.list and tell the person what it shows before the call is "
            "sent again; the same call makes no second group.",
            http_status=getattr(exc, "http_status", None) or 502,
            azure_error_code=getattr(exc, "azure_error_code", None),
            azure_message=getattr(exc, "azure_message", None),
            remediation=(
                "Read the group with azure.migrate.group.list first and tell the person what "
                "it shows."
            ),
        ) from exc


async def _group_result(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    names: Mapping[str, str],
    steps: list[dict[str, Any]],
    not_sent: str | None,
) -> dict[str, Any]:
    """The answer of a group write: the steps that ran and the group as Azure reads it now."""
    group: dict[str, Any] | None = None
    poll_error: str | None = None
    try:
        group = await _read_group(connector, operator, target, names)
    except POLL_ERRORS as exc:
        poll_error = f"The group was changed but could not be read back: {poll_error_text(exc)}"
    return {"steps": steps, "group": group, "poll_error": poll_error, "not_sent": not_sent}


async def group_create_impl(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """``azure.migrate.group.create``: make a group, then add the machines named.

    The ``PUT`` carries the caller's group name, so the same call again makes
    no second group. The machines are added with ``updateMachines``, which
    changes nothing for a machine that is already in the group.
    """
    names = {**project_params(params), "group": migrate_name_param(params, "group")}
    machines = _machine_names(params.get("machines"), "machines")
    group_type = params.get("group_type", "Default")
    if group_type not in ("Default", "Import"):
        raise ValueError("group_type must be Default or Import.")
    steps: list[dict[str, Any]] = []
    created = await arm_write(
        connector,
        operator,
        target,
        "PUT",
        _paths(target, MIGRATE_GROUP_PATH, names),
        MIGRATE_API_VERSION,
        {"properties": {"groupType": group_type}},
        resource_id=_paths(target, MIGRATE_GROUP_PATH, names),
        repeatable=True,
    )
    steps.append(
        {
            "step": "group_put",
            "sent": True,
            "done": created.done,
            "operation": created.operation,
            "poll_error": created.poll_error,
        }
    )
    not_sent: str | None = None
    if machines and not created.done:
        steps.append(_not_sent("Add", machines))
        not_sent = _waiting_text("making the group", "Adding the machines")
    elif machines:
        steps.append(
            await _step(
                _update_machines(connector, operator, target, names, "Add", machines),
                target,
                done="The group was made.",
            )
        )
    return await _group_result(connector, operator, target, names, steps, not_sent)


async def group_update_impl(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """``azure.migrate.group.update``: add machines to a group and take machines out.

    ``add`` runs first, then ``remove``. A machine named in both lists is
    refused, because the result would depend on the order.
    """
    names = {**project_params(params), "group": migrate_name_param(params, "group")}
    add = _machine_names(params.get("add"), "add")
    remove = _machine_names(params.get("remove"), "remove")
    if not add and not remove:
        raise ValueError("Name at least one machine in add or remove.")
    both = [name for name in add if name in remove]
    if both:
        raise ValueError("A machine cannot be in both add and remove.")
    steps: list[dict[str, Any]] = []
    not_sent: str | None = None
    if add:
        steps.append(await _update_machines(connector, operator, target, names, "Add", add))
    if remove and add and not steps[-1]["done"]:
        steps.append(_not_sent("Remove", remove))
        not_sent = _waiting_text("adding the machines", "Taking machines out")
    elif remove:
        steps.append(
            await _step(
                _update_machines(connector, operator, target, names, "Remove", remove),
                target,
                done="The machines were added." if add else "Nothing was changed before.",
            )
        )
    return await _group_result(connector, operator, target, names, steps, not_sent)


# ----------------------------------------------------------------------
# Assessment
# ----------------------------------------------------------------------


def assessment_body(params: Mapping[str, Any]) -> dict[str, Any]:
    """The ``PUT`` body of an Azure VM assessment, from the checked parameters."""
    sizing = SIZING_VALUES[params["sizing"]]
    pricing = PRICING_VALUES[params.get("pricing", "pay_as_you_go")]
    return {
        "properties": {
            "azureLocation": params["region"],
            "currency": params.get("currency", "EUR"),
            "sizingCriterion": sizing,
            "reservedInstance": pricing,
            "azureHybridUseBenefit": "Yes" if params.get("hybrid_benefit") else "No",
            "scalingFactor": float(params.get("comfort_factor", 1.0)),
            "azurePricingTier": "Standard",
            "azureOfferCode": _PAY_AS_YOU_GO_OFFER,
            "percentile": "Percentile95",
            "timeRange": "Day",
        }
    }


#: The parameter behind a setting of the body, for the error text. Other settings are fixed.
_SETTING_NAMES: Final[Mapping[str, str]] = {
    "azureLocation": "region",
    "currency": "currency",
    "sizingCriterion": "sizing",
    "sizingCriteria": "sizing",
    "reservedInstance": "pricing",
    "reservedInstanceForVm": "pricing",
    "savingsOptions": "pricing",
    "azureHybridUseBenefit": "hybrid_benefit",
    "osLicense": "hybrid_benefit",
    "sqlServerLicense": "hybrid_benefit",
    "scalingFactor": "comfort_factor",
    "nodeTypes": "node_types",
    "serverGroupId": "group",
}


def _same_setting(have: object, want: object) -> bool:
    if isinstance(want, list):
        return (
            isinstance(have, list)
            and all(isinstance(item, str) for item in have)
            and {item.casefold() for item in have} == {item.casefold() for item in want}
        )
    if isinstance(want, float):
        return (
            isinstance(have, int | float)
            and not isinstance(have, bool)
            and abs(float(have) - want) <= 1e-6
        )
    return isinstance(have, str) and have.casefold() == str(want).casefold()


def _settings(want: Mapping[str, Any], have: object) -> Iterator[tuple[str, object, object]]:
    """Each setting of *want*, also inside a nested block, with the value in *have*."""
    for field, value in want.items():
        found = have.get(field) if isinstance(have, Mapping) else None
        if isinstance(value, Mapping):
            yield from _settings(value, found)
        else:
            yield field, value, found


def _differences(existing: object, body: Mapping[str, Any]) -> list[str]:
    """The settings of an existing assessment that differ from the wanted body.

    Every setting the body sends is compared with Azure's own field, so an
    assessment with another offer, percentile or time range never counts
    as the same.
    """
    names = [
        _SETTING_NAMES.get(field, field)
        for field, want, have in _settings(body, existing)
        if not _same_setting(have, want)
    ]
    return list(dict.fromkeys(names))


async def _existing_assessment(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    resource_id: str,
) -> dict[str, Any] | None:
    """Azure's own answer for the assessment, or ``None`` when there is none."""
    try:
        return await connector.arm_get(
            target,
            resource_id,
            operator=operator,
            api_version=MIGRATE_API_VERSION,
        )
    except AzureNotFoundError:
        return None


def status_in(row: Mapping[str, Any] | None, statuses: frozenset[str]) -> bool:
    status = row.get("status") if row else None
    return isinstance(status, str) and status.casefold() in statuses


def _is_final(row: Mapping[str, Any]) -> bool:
    """True when the assessment's numbers do not change by themselves any more."""
    return status_in(row, ASSESSMENT_COMPUTED_STATUSES | ASSESSMENT_FAILED_STATUSES)


async def _create_or_check(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    resource_id: str,
    body: dict[str, Any],
    name: str,
) -> tuple[dict[str, Any] | None, WriteOutcome | None]:
    """Make the assessment when it is missing, or check the settings of the one there.

    Runs under one PostgreSQL lock per assessment, shared by every MEHO
    worker: two MEHO calls never both see it missing and both send a ``PUT``
    (a second ``PUT`` would change the first one's settings). Returns
    Azure's answer for an existing assessment, or the outcome of the ``PUT``.
    """
    async with advisory_lock(
        lock_key("assessment", resource_id),
        subsystem="azure_migrate_assessment",
        wait_seconds=_ASSESSMENT_LOCK_WAIT_SECONDS,
    ) as locked:
        if not locked:
            raise AzureConflictError(
                f"Azure target {target.name!r}: another call is still making assessment "
                f"{name!r}. MEHO sent nothing.",
                http_status=409,
                azure_error_code=None,
                azure_message=None,
                remediation="Send the same call again in a few minutes.",
            )
        existing = await _existing_assessment(connector, operator, target, resource_id)
        if existing is not None:
            differs = _differences(existing, body)
            if differs:
                raise ValueError(
                    f"Assessment {name!r} already exists with other settings "
                    f"({', '.join(differs)}). MEHO did not change it. Use a new assessment "
                    "name."
                )
            return existing, None
        outcome = await arm_write(
            connector,
            operator,
            target,
            "PUT",
            resource_id,
            MIGRATE_API_VERSION,
            body,
            resource_id=resource_id,
            repeatable=True,
        )
        return None, outcome


async def create_and_follow(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    resource_id: str,
    body: dict[str, Any],
    *,
    name: str,
    to_row: Callable[[Mapping[str, Any]], dict[str, Any]],
    read_op: str,
) -> dict[str, Any]:
    """Make the assessment *resource_id* when it is missing, and read it until it is computed.

    An assessment of this name that already has the same settings is not sent
    again: its computation is followed. One with other settings is refused,
    so a retry or a second caller never changes an assessment someone else
    reads. *to_row* turns Azure's answer into the row of the result;
    *read_op* is the operation to call when the assessment could not be read.
    """
    existing, outcome = await _create_or_check(connector, operator, target, resource_id, body, name)

    async def read() -> dict[str, Any]:
        payload: object = await connector.arm_get(
            target, resource_id, operator=operator, api_version=MIGRATE_API_VERSION
        )
        return to_row(payload if isinstance(payload, Mapping) else {})

    errors: list[str] = []
    if outcome is not None and outcome.poll_error:
        errors.append(outcome.poll_error)
    row = None if existing is None else to_row(existing)
    try:
        polled, _ = await poll_until(read, _is_final)
        row = polled
    except POLL_ERRORS as exc:
        errors.append(
            f"The assessment was sent but could not be read: {poll_error_text(exc)} "
            f"Call {read_op} to see where it stands."
        )
    return {
        "state": "existing" if existing is not None else "created",
        "done": status_in(row, ASSESSMENT_COMPUTED_STATUSES),
        "failed": status_in(row, ASSESSMENT_FAILED_STATUSES),
        "status": row.get("status") if row else None,
        "machine_count": row.get("machine_count") if row else None,
        "readiness_summary": row.get("readiness_summary", {}) if row else {},
        "assessment": row,
        "operation": outcome.operation if outcome is not None else None,
        "poll_error": " ".join(errors) or None,
    }


async def assessment_create_impl(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """``azure.migrate.assessment.create``: make an Azure VM assessment and follow it.

    Reads the assessment until Azure has computed it, until Azure says it
    cannot (``failed``), or until MEHO's wait is over (``done`` is false
    then). :func:`create_and_follow` says what a repeated call does.
    """
    names = {
        **project_params(params),
        "group": migrate_name_param(params, "group"),
        "assessment": migrate_name_param(params, "assessment"),
    }
    body = assessment_body(params)
    return await create_and_follow(
        connector,
        operator,
        target,
        _paths(target, MIGRATE_ASSESSMENT_WRITE_PATH, names),
        body,
        name=names["assessment"],
        to_row=lambda item: assessment_row(item, group=names["group"]),
        read_op="azure.migrate.assessment.list",
    )
