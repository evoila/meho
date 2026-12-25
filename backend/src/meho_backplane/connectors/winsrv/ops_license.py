# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``winsrv.system.license`` -- is this Windows Server activated, and until when?

Reads the ``SoftwareLicensingProduct`` CIM class, the source of ``slmgr /dlv``: the Windows product
with an installed product key. The script never selects a product key field, so no part of a key
leaves the host.

An answer that is not clear ends the call with an error: no Windows product with a key, more than
one, a status that Microsoft does not list, or a missing time. It never reads as "not activated".

The end date is the clock of the host plus ``GracePeriodRemaining`` (minutes). For a volume licence
that is the time until the host must activate again.

Reference: https://learn.microsoft.com/en-us/previous-versions/windows/desktop/sppwmi/softwarelicensingproduct
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from meho_backplane.connectors._shared.pwsh import pwsh_run
from meho_backplane.connectors.winsrv.ops import SSH_TRANSPORT_NOTE, WinsrvOp

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.winsrv.connector import WinsrvConnector

__all__ = ["LICENSE_OPS", "LICENSE_SCRIPT", "license_fields", "winsrv_license"]

#: The application id of Windows itself; other products (Office) have their own.
_WINDOWS: Final = "55c92734-d682-4d71-983e-d6ec3f16059f"

LICENSE_SCRIPT: Final[str] = (
    "$ErrorActionPreference = 'Stop'; "
    "$found = @(Get-CimInstance -ClassName SoftwareLicensingProduct "
    f"-Filter \"ApplicationID = '{_WINDOWS}' AND PartialProductKey IS NOT NULL\" "
    "| Where-Object { $_.LicenseIsAddon -ne $true }); "
    "$rows = @($found | ForEach-Object { @{ "
    "Name = $_.Name; "
    "Description = $_.Description; "
    "Channel = $_.ProductKeyChannel; "
    "LicenseStatus = $_.LicenseStatus; "
    "MinutesLeft = $_.GracePeriodRemaining; "
    "EvaluationEndDate = if ($_.EvaluationEndDate) "
    "{ $_.EvaluationEndDate.ToUniversalTime().ToString('o') } else { $null } } }); "
    "ConvertTo-Json -Depth 4 -Compress -InputObject @{ "
    "Now = [DateTime]::UtcNow.ToString('o'); Products = $rows }"
)

#: ``LicenseStatus`` as Microsoft lists it.
_STATUS: Final[dict[int, str]] = {
    0: "Unlicensed",
    1: "Licensed",
    2: "OOBGrace",
    3: "OOTGrace",
    4: "NonGenuineGrace",
    5: "Notification",
    6: "ExtendedGrace",
}

#: Windows gives this year for "no date set".
_NO_DATE_YEAR: Final = 1601


def _time(value: Any, what: str) -> datetime:
    """The UTC time in *value*, or raise. .NET writes seven digits of a second."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"the host gave no readable {what}") from None
    if parsed.tzinfo is None:
        raise ValueError(f"the host gave no readable {what}")
    return parsed.astimezone(UTC).replace(microsecond=0)


def _whole_number(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"the host gave no readable {what}")
    return value


def license_fields(payload: Any) -> dict[str, Any]:
    """The answer of the operation from the answer of the host; raise when it is not clear."""
    products = payload.get("Products") if isinstance(payload, dict) else None
    if not isinstance(products, list) or not all(isinstance(row, dict) for row in products):
        raise ValueError("the licence script did not return a list of products")
    if len(products) != 1:
        raise ValueError(
            f"the host lists {len(products)} Windows products with a product key; expected one"
        )
    row = products[0]
    code = _whole_number(row.get("LicenseStatus"), "licence status")
    if code not in _STATUS:
        raise ValueError(f"the host gave the unknown licence status {code}")
    minutes = _whole_number(row.get("MinutesLeft"), "time left")
    now = _time(payload.get("Now"), "clock time")
    end = row.get("EvaluationEndDate")
    evaluation_end = None if end is None else _time(end, "evaluation end date")
    if evaluation_end is not None and evaluation_end.year <= _NO_DATE_YEAR:
        evaluation_end = None
    kind = " ".join(str(row.get(key) or "") for key in ("Name", "Description", "Channel"))
    return {
        "product": row.get("Name"),
        "channel": row.get("Channel"),
        "evaluation": "eval" in kind.lower(),
        "status": _STATUS[code],
        "activated": code == 1,
        "minutes_left": minutes or None,
        "days_left": minutes // 1440 if minutes else None,
        "ends_at": (now + timedelta(minutes=minutes)).isoformat() if minutes else None,
        "evaluation_end_date": evaluation_end.isoformat() if evaluation_end else None,
        "read_at": now.isoformat(),
    }


async def winsrv_license(
    connector: WinsrvConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``winsrv.system.license`` (safe)."""
    del params  # declared empty in schema; intentionally ignored
    # The class asks the licence service, which can take longer than other reads.
    payload = await pwsh_run(connector, target, LICENSE_SCRIPT, operator=operator, timeout=60.0)
    return license_fields(payload)


def _field(type_: str | list[str], description: str, **extra: Any) -> dict[str, Any]:
    return {"type": type_, "description": description, **extra}


LICENSE_OPS: tuple[WinsrvOp, ...] = (
    WinsrvOp(
        op_id="winsrv.system.license",
        handler_attr="winsrv_license",
        summary="Show if a Windows Server is activated and when its licence or evaluation ends.",
        description=(
            "Reads the SoftwareLicensingProduct CIM class and returns product, channel, "
            "evaluation, status, activated, minutes_left, days_left, ends_at, evaluation_end_date "
            "and read_at. Read-only. Never returns a product key or a part of one."
        ),
        parameter_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
            "examples": [{}],
        },
        response_schema={
            "type": "object",
            "properties": {
                "product": _field(["string", "null"], "Product name with its edition."),
                "channel": _field(
                    ["string", "null"], "Channel of the key, for example Retail or Volume:GVLK."
                ),
                "evaluation": _field("boolean", "True for an evaluation edition."),
                "status": _field(
                    "string", "The licence status of Windows.", enum=list(_STATUS.values())
                ),
                "activated": _field("boolean", "True when the status is Licensed."),
                "minutes_left": _field(
                    ["integer", "null"],
                    "Minutes until the licence, the evaluation or the grace time ends. Null when "
                    "Windows counts no time: activated for good, or the time is over.",
                ),
                "days_left": _field(["integer", "null"], "The same in whole days."),
                "ends_at": _field(["string", "null"], "The end date in UTC, or null as above."),
                "evaluation_end_date": _field(
                    ["string", "null"],
                    "Date after which this product cannot be activated, when Windows has one.",
                ),
                "read_at": _field("string", "The clock of the host in UTC at the read."),
            },
            "required": ["status", "activated", "evaluation", "days_left", "ends_at", "read_at"],
            "additionalProperties": False,
        },
        group_key="system",
        tags=("read-only", "system", "license", "activation"),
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
        llm_instructions={
            "when_to_call": (
                "Call to see if a Windows Server is activated, or how long an evaluation still "
                "runs. An evaluation host that is not activated in time, or whose evaluation is "
                "over, shuts down by itself. " + SSH_TRANSPORT_NOTE
            ),
            "output_shape": (
                "{product, channel, evaluation, status, activated, minutes_left, days_left, "
                "ends_at, evaluation_end_date, read_at}. activated true with days_left null: no "
                "end date. activated true with days_left: the evaluation or the volume licence "
                "runs until ends_at. activated false with days_left: the time left to activate. "
                "activated false with days_left null: the time is over."
            ),
            "next_step": (
                "For a regular check, watch activated and days_left. MEHO does not activate "
                "Windows; a person does that on the host."
            ),
        },
    ),
)
