# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""winsrv storage ops — disk/volume/iSCSI reads (safe) + iSCSI connect / disk format.

Storage is driven by the ``Storage`` module (``Get-Disk`` / ``Get-Volume`` /
``Initialize-Disk`` / ``New-Partition`` / ``Format-Volume``) and the ``iSCSI``
module (``Get-IscsiTarget`` / ``Connect-IscsiTarget``) over the shared
PowerShell-over-SSH transport. This is the shared-disk path of a SQL Server failover cluster:
attach an iSCSI target, then provision the raw disk into a volume.

``iscsi.connect`` and ``disk.format`` are ``dangerous`` (recoverable
provisioning). ``iscsi.connect`` also waits for a person's approval: the
host connects to the portal address the caller gives, so that field
carries the caller-address marker
(:mod:`meho_backplane.operations.caller_address`). ``disk.format`` is
non-destructive by construction: it
``Initialize-Disk``s only a ``RAW`` disk and ``New-Partition -UseMaximumSize``
only allocates **unallocated** space, so it never removes an existing
partition or its data. It fails closed on a disk that already carries a
partition table (``PartitionStyle != RAW``) unless ``force=true`` is passed;
``force=true`` then only provisions the disk's free space (a full disk fails
at ``New-Partition``), it does **not** wipe. A true data-destroying wipe
(``Clear-Disk -RemoveData``) is deliberately NOT offered here — it would be a
separate ``dangerous`` op with its own ticket, per the #3259 tier doctrine.

Deferred: iSCSI CHAP
--------------------

``Connect-IscsiTarget`` supports CHAP (``-ChapUsername`` / ``-ChapSecret``),
but the secret would land in the ``-EncodedCommand`` script — a violation of
the shared transport's secret-hygiene contract (see
:mod:`~meho_backplane.connectors._shared.pwsh`). CHAP is therefore out of
scope for this cut (connect against a trusted lab fabric); a Vault-brokered
CHAP flow is a follow-up.

PowerShell injection safety
---------------------------

Operator-supplied strings (IQN / portal address / volume label) are
interpolated only inside single-quoted PowerShell literals via
:func:`~meho_backplane.connectors._shared.pwsh.ps_single_quote`. The disk
number, portal port, and drive letter are Python-validated (int / bounded
enum / single ``[A-Za-z]``); booleans render as ``$true`` / ``$false``.

Failed reads
------------

The three list reads catch a failure in the script and answer only the
PowerShell error category, never the error text (it can hold a secret; the
same rule as :mod:`~meho_backplane.connectors.windows_dns.topology`). The
handler raises :class:`WinsrvReadError` with a fixed sentence that names the
command and the category. ``winsrv.storage.iscsi.list`` first reads the state
of the ``MSiSCSI`` service; when it is not running the answer is an empty list
with a note, and ``Get-IscsiTarget`` is not run. No read starts a service.

References
----------

* ``Get-Disk`` / ``Get-Volume`` / ``Initialize-Disk`` / ``New-Partition`` /
  ``Format-Volume`` (Storage, Windows Server 2022) and ``Get-IscsiTarget`` /
  ``Connect-IscsiTarget`` (iSCSI):
  https://learn.microsoft.com/en-us/powershell/module/storage/ ,
  https://learn.microsoft.com/en-us/powershell/module/iscsi/
"""

from __future__ import annotations

import string
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from meho_backplane.connectors._shared.pwsh import ps_single_quote, pwsh_run
from meho_backplane.connectors.winsrv.ops import SSH_TRANSPORT_NOTE, WinsrvOp, normalise_json_rows
from meho_backplane.operations.attribute_rules import Credential
from meho_backplane.operations.caller_address import CALLER_ADDRESS_MARKER
from meho_backplane.operations.effect_sentence import register_effect_sentence
from meho_backplane.own_message import ConnectorOwnMessage

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.winsrv.connector import WinsrvConnector

__all__ = [
    "STORAGE_OPS",
    "WinsrvReadError",
    "winsrv_disk_format",
    "winsrv_disk_list",
    "winsrv_iscsi_connect",
    "winsrv_iscsi_list",
    "winsrv_volume_list",
]

_DISK_SELECT: str = (
    "Number, FriendlyName, SerialNumber, PartitionStyle, "
    "OperationalStatus, HealthStatus, Size, BusType"
)
_VOLUME_SELECT: str = (
    "DriveLetter, FileSystemLabel, FileSystem, DriveType, HealthStatus, SizeRemaining, Size"
)
_ISCSI_SELECT: str = "NodeAddress, IsConnected"

_SUPPORTED_FILESYSTEMS: frozenset[str] = frozenset({"NTFS", "ReFS"})


#: The names of the PowerShell ``System.Management.Automation.ErrorCategory`` list.
_ERROR_CATEGORIES: frozenset[str] = frozenset(
    [
        "NotSpecified",
        "OpenError",
        "CloseError",
        "DeviceError",
        "DeadlockDetected",
        "InvalidArgument",
        "InvalidData",
        "InvalidOperation",
        "InvalidResult",
        "InvalidType",
        "MetadataError",
        "NotImplemented",
        "NotInstalled",
        "ObjectNotFound",
        "OperationStopped",
        "OperationTimeout",
        "SyntaxError",
        "ParserError",
        "PermissionDenied",
        "ResourceBusy",
        "ResourceExists",
        "ResourceUnavailable",
        "ReadError",
        "WriteError",
        "FromStdErr",
        "SecurityError",
        "ProtocolError",
        "ConnectionError",
        "AuthenticationError",
        "LimitsExceeded",
        "QuotaExceeded",
        "NotEnabled",
    ]
)

#: Non-running ``ServiceControllerStatus`` names (plus ``missing``) for
#: ``winsrv.storage.iscsi.list``. ``Running`` is excluded because a running
#: service must return ``rows`` from ``Get-IscsiTarget``, never an empty list.
_NON_RUNNING_SERVICE_STATES: frozenset[str] = frozenset(
    [
        "Stopped",
        "StartPending",
        "StopPending",
        "ContinuePending",
        "PausePending",
        "Paused",
        "missing",
    ]
)

#: Allowed cmdlet names in a ``winsrv.storage.iscsi.list`` failure payload.
_ISCSI_ERROR_CMDLETS: frozenset[str] = frozenset({"Get-Service", "Get-IscsiTarget"})

_ISCSI_SERVICE_NOTE: str = (
    "The Microsoft iSCSI Initiator service (MSiSCSI) is not running on this "
    "server, so it has no iSCSI connection. MEHO did not start it."
)


class WinsrvReadError(ConnectorOwnMessage, RuntimeError):
    """A storage read failed on the host; the text names the command and category."""

    message_in_summary = True

    def __init__(self, cmdlet: str, category: Any) -> None:
        name = (
            category if isinstance(category, str) and category in _ERROR_CATEGORIES else "unknown"
        )
        super().__init__(
            f"{cmdlet} failed on the host (PowerShell error category: {name}). "
            "MEHO does not show the host's error text."
        )
        self.cmdlet = cmdlet
        self.category = name


def _read_script(cmdlet: str, select: str) -> str:
    """Return the script that runs *cmdlet* and answers rows or the error category only."""
    return (
        "try { "
        f"$x = @({cmdlet} | Select-Object {select}); "
        "ConvertTo-Json -Depth 3 -InputObject @{ ok = $true; rows = $x; total = $x.Count } "
        "} catch { "
        "ConvertTo-Json -Compress -InputObject @{ ok = $false; "
        "category = $_.CategoryInfo.Category.ToString() } "
        "}"
    )


def _rows_or_raise(payload: Any, cmdlet: str) -> dict[str, Any]:
    """Return the ``{rows, total}`` envelope, or raise :class:`WinsrvReadError`."""
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        category = payload.get("category") if isinstance(payload, dict) else None
        raise WinsrvReadError(cmdlet, category)
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, (list, dict)) or (
        isinstance(raw_rows, list) and any(not isinstance(item, dict) for item in raw_rows)
    ):
        raise WinsrvReadError(cmdlet, None)
    rows = normalise_json_rows(raw_rows)
    return {"rows": rows, "total": len(rows)}


async def _list_read(
    connector: WinsrvConnector,
    target: Any,
    cmdlet: str,
    select: str,
    operator: Operator | None,
) -> dict[str, Any]:
    """Run a read cmdlet under ``'Stop'`` and return the ``{rows, total}`` envelope."""
    script = "$ErrorActionPreference = 'Stop'; " + _read_script(cmdlet, select)
    payload = await pwsh_run(connector, target, script, operator=operator)
    return _rows_or_raise(payload, cmdlet)


async def winsrv_disk_list(
    connector: WinsrvConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``winsrv.storage.disk.list`` — ``Get-Disk`` (list-shaped)."""
    del params
    return await _list_read(connector, target, "Get-Disk", _DISK_SELECT, operator)


async def winsrv_volume_list(
    connector: WinsrvConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``winsrv.storage.volume.list`` — ``Get-Volume`` (list-shaped)."""
    del params
    return await _list_read(connector, target, "Get-Volume", _VOLUME_SELECT, operator)


async def winsrv_iscsi_list(
    connector: WinsrvConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``winsrv.storage.iscsi.list`` — ``Get-IscsiTarget`` (list-shaped).

    Reads the ``MSiSCSI`` service first. When it is missing or not running the
    answer is an empty list with ``service_state`` and a note. Any SCM or
    permission error from ``Get-Service`` fails closed with
    :class:`WinsrvReadError`.
    """
    del params
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$state = $null; "
        "try { "
        "$svc = Get-Service -Name MSiSCSI; "
        "$state = if ($svc) { $svc.Status.ToString() } else { 'missing' } "
        "} catch { "
        "$cat = $_.CategoryInfo.Category.ToString(); "
        "if ($cat -eq 'ObjectNotFound') { $state = 'missing' } else { "
        "ConvertTo-Json -Compress -InputObject @{ ok = $false; cmdlet = 'Get-Service'; "
        "category = $cat }; return "
        "} "
        "}; "
        "if ($state -ne 'Running') { "
        "ConvertTo-Json -Compress -InputObject @{ ok = $true; service_state = $state } "
        "} else { " + _read_script("Get-IscsiTarget", _ISCSI_SELECT) + " }"
    )
    payload = await pwsh_run(connector, target, script, operator=operator)
    if not isinstance(payload, dict):
        raise WinsrvReadError("Get-IscsiTarget", None)
    if payload.get("ok") is not True:
        raw_cmdlet = payload.get("cmdlet")
        cmdlet = (
            raw_cmdlet
            if isinstance(raw_cmdlet, str) and raw_cmdlet in _ISCSI_ERROR_CMDLETS
            else "Get-IscsiTarget"
        )
        raise WinsrvReadError(cmdlet, payload.get("category"))
    if "service_state" in payload:
        state = payload["service_state"]
        if not isinstance(state, str) or state not in _NON_RUNNING_SERVICE_STATES:
            raise WinsrvReadError("Get-IscsiTarget", None)
        return {"rows": [], "total": 0, "service_state": state, "note": _ISCSI_SERVICE_NOTE}
    envelope = _rows_or_raise(payload, "Get-IscsiTarget")
    return {**envelope, "service_state": "Running", "note": None}


async def winsrv_iscsi_connect(
    connector: WinsrvConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``winsrv.storage.iscsi.connect`` (dangerous) — ``Connect-IscsiTarget``.

    Connects the local initiator to the iSCSI target identified by its IQN
    (``node_address``), optionally naming the target portal address / port
    and whether the session persists across reboots. No CHAP (see the module
    docstring).
    """
    node_address: str = params["node_address"]
    is_persistent = "$true" if params.get("is_persistent", True) else "$false"
    clauses = [f"Connect-IscsiTarget -NodeAddress {ps_single_quote(node_address)}"]
    if params.get("target_portal_address"):
        clauses.append(f"-TargetPortalAddress {ps_single_quote(params['target_portal_address'])}")
    port = params.get("target_portal_port")
    if port is not None:
        if not isinstance(port, int) or isinstance(port, bool) or not (0 < port <= 65535):
            raise ValueError(f"target_portal_port must be a TCP port 1-65535; got {port!r}")
        clauses.append(f"-TargetPortalPortNumber {port}")
    clauses.append(f"-IsPersistent {is_persistent}")
    connect_expr = " ".join(clauses)
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"$s = {connect_expr}; "
        "ConvertTo-Json -Depth 3 -Compress -InputObject @{ "
        "ok = $true; node_address = $s.TargetNodeAddress; "
        "is_connected = [bool]$s.IsConnected; is_persistent = [bool]$s.IsPersistent }"
    )
    payload = await pwsh_run(connector, target, script, operator=operator)
    data = payload if isinstance(payload, dict) else {}
    return {
        "node_address": node_address,
        "action": "connect",
        "is_connected": bool(data.get("is_connected")),
        "is_persistent": bool(data.get("is_persistent")),
        "op_class": "write",
    }


def _validate_drive_letter(raw: Any) -> str | None:
    """Return an uppercased single-letter drive letter, or ``None`` when absent.

    Accepts only ASCII ``A-Z`` / ``a-z`` (``string.ascii_letters``) — not
    ``str.isalpha`` (which admits Unicode letters), so the Python check agrees
    with the schema's ``^[A-Za-z]$`` pattern exactly.
    """
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) != 1 or raw not in string.ascii_letters:
        raise ValueError(f"drive_letter must be a single ASCII letter A-Z; got {raw!r}")
    return raw.upper()


async def winsrv_disk_format(
    connector: WinsrvConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``winsrv.storage.disk.format`` (dangerous) — provision a raw disk.

    Initializes disk ``disk_number`` (GPT, only when it is ``RAW``), creates a
    ``-UseMaximumSize`` partition from unallocated space (with ``drive_letter``
    or an auto-assigned letter), and formats that new volume (``NTFS`` default
    / ``ReFS``, optional ``label``). Non-destructive: it never removes an
    existing partition or its data. Fails closed on a non-``RAW`` disk unless
    ``force=true``, which then only provisions the disk's free space.
    """
    disk_number = params["disk_number"]
    if not isinstance(disk_number, int) or isinstance(disk_number, bool) or disk_number < 0:
        raise ValueError(f"disk_number must be a non-negative integer; got {disk_number!r}")
    filesystem = params.get("filesystem", "NTFS")
    if filesystem not in _SUPPORTED_FILESYSTEMS:
        raise ValueError(
            f"filesystem must be one of {sorted(_SUPPORTED_FILESYSTEMS)}; got {filesystem!r}"
        )
    drive_letter = _validate_drive_letter(params.get("drive_letter"))
    force = "$true" if params.get("force") is True else "$false"

    letter_clause = f"-DriveLetter {drive_letter}" if drive_letter else "-AssignDriveLetter"
    label_clause = ""
    if params.get("label"):
        label_clause = f" -NewFileSystemLabel {ps_single_quote(params['label'])}"

    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"$d = Get-Disk -Number {disk_number}; "
        f"if ($d.PartitionStyle -ne 'RAW' -and -not {force}) {{ "
        f'throw "disk {disk_number} is not RAW (PartitionStyle=$($d.PartitionStyle)); '
        'pass force=true to provision its free space" }; '
        f"if ($d.PartitionStyle -eq 'RAW') {{ "
        f"Initialize-Disk -Number {disk_number} -PartitionStyle GPT | Out-Null }}; "
        f"$p = New-Partition -DiskNumber {disk_number} -UseMaximumSize {letter_clause}; "
        f"$v = Format-Volume -Partition $p -FileSystem {ps_single_quote(filesystem)}"
        f"{label_clause} -Confirm:$false -Force; "
        "ConvertTo-Json -Compress -InputObject @{ ok = $true; "
        f"disk = {disk_number}; drive_letter = $v.DriveLetter.ToString(); "
        "filesystem = $v.FileSystem }"
    )
    payload = await pwsh_run(connector, target, script, operator=operator)
    data = payload if isinstance(payload, dict) else {}
    return {
        "disk_number": disk_number,
        "action": "format",
        "drive_letter": data.get("drive_letter"),
        "filesystem": data.get("filesystem"),
        "op_class": "write",
    }


def _list_op(
    op_id: str,
    handler_attr: str,
    noun: str,
    cmdlet: str,
    fields: str,
    *,
    effect: Literal["read", "change"],
    deletes: bool,
    cannot_be_undone: bool,
    runs_caller_code: bool,
    turns_off_safeguard: bool,
    interrupts_service: bool,
    credential: Credential | None = None,
    caller_address: bool | None = None,
    changes_rights: bool | None = None,
    extra_properties: dict[str, Any] | None = None,
    extra_text: str = "",
) -> WinsrvOp:
    """Build one safe storage list op."""
    return WinsrvOp(
        op_id=op_id,
        handler_attr=handler_attr,
        summary=f"List {noun} via ``{cmdlet}`` (list-shaped, JSONFlux-reduced).",
        description=(
            f"Runs ``{cmdlet}`` and returns one row per {noun} ({fields}). "
            "Read-only; the standard ``{rows, total}`` envelope is JSONFlux-"
            "reduced to a handle for large result sets." + extra_text
        ),
        parameter_schema={"type": "object", "properties": {}, "additionalProperties": False},
        response_schema={
            "type": "object",
            "properties": {
                "rows": {"type": "array", "items": {"type": "object"}},
                "total": {"type": "integer"},
                **(extra_properties or {}),
            },
            "required": ["rows", "total"],
            "additionalProperties": True,
        },
        group_key="storage",
        tags=("read-only", "storage", "inventory"),
        safety_level="safe",
        requires_approval=False,
        effect=effect,
        deletes=deletes,
        cannot_be_undone=cannot_be_undone,
        runs_caller_code=runs_caller_code,
        turns_off_safeguard=turns_off_safeguard,
        interrupts_service=interrupts_service,
        credential=credential,
        changes_rights=changes_rights,
        caller_address=caller_address,
        llm_instructions={
            "when_to_use": (
                f"Call to enumerate {noun} on a Windows Server host (e.g. "
                "before connecting an iSCSI target or formatting a new disk). "
                "Read-only. A failure on the host names the command and its "
                "PowerShell error category, never the host's error text. " + SSH_TRANSPORT_NOTE
            ),
            "parameter_hints": {},
            "output_shape": f"{{'rows': [{{{fields}}}], 'total': <int>}}.",
        },
    )


STORAGE_OPS: tuple[WinsrvOp, ...] = (
    _list_op(
        "winsrv.storage.disk.list",
        "winsrv_disk_list",
        "physical disks",
        "Get-Disk",
        "Number, FriendlyName, PartitionStyle, OperationalStatus, Size, BusType",
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
    ),
    _list_op(
        "winsrv.storage.volume.list",
        "winsrv_volume_list",
        "volumes",
        "Get-Volume",
        "DriveLetter, FileSystemLabel, FileSystem, SizeRemaining, Size",
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
    ),
    _list_op(
        "winsrv.storage.iscsi.list",
        "winsrv_iscsi_list",
        "iSCSI initiator targets",
        "Get-IscsiTarget",
        "NodeAddress, IsConnected",
        extra_properties={
            "service_state": {"type": "string"},
            "note": {"type": ["string", "null"]},
        },
        extra_text=" MSiSCSI not running: an empty list, ``service_state`` and a ``note``.",
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
    ),
    WinsrvOp(
        op_id="winsrv.storage.iscsi.connect",
        handler_attr="winsrv_iscsi_connect",
        summary="Connect the initiator to an iSCSI target via ``Connect-IscsiTarget``.",
        description=(
            "Runs ``Connect-IscsiTarget -NodeAddress <iqn>`` (optionally "
            "``-TargetPortalAddress`` / ``-TargetPortalPortNumber`` / "
            "``-IsPersistent``). No CHAP (the secret can't ride the pwsh "
            "transport — connect against a trusted fabric). This is the SQL-FCI "
            "shared-disk attach step."
        ),
        parameter_schema={
            "type": "object",
            "properties": {
                "node_address": {
                    "type": "string",
                    "minLength": 1,
                    "pattern": "\\S",
                    "description": "The discovered target IQN (``-NodeAddress``).",
                },
                "target_portal_address": {
                    "type": "string",
                    CALLER_ADDRESS_MARKER: True,
                    "description": "Optional target portal IP/DNS (``-TargetPortalAddress``).",
                },
                "target_portal_port": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 65535,
                    "description": "Optional target portal TCP port (default 3260).",
                },
                "is_persistent": {
                    "type": "boolean",
                    "description": (
                        "Reconnect the session automatically after reboot "
                        "(``-IsPersistent``). Default true — SQL FCI shared "
                        "disks want persistent sessions."
                    ),
                },
            },
            "required": ["node_address"],
            "additionalProperties": False,
        },
        response_schema={
            "type": "object",
            "properties": {
                "node_address": {"type": "string"},
                "action": {"type": "string"},
                "is_connected": {"type": "boolean"},
                "is_persistent": {"type": "boolean"},
                "op_class": {"type": "string", "enum": ["write"]},
            },
            "required": ["node_address", "action", "op_class"],
            "additionalProperties": True,
        },
        group_key="storage",
        tags=("write", "storage", "iscsi", "connect"),
        safety_level="dangerous",
        requires_approval=True,
        effect="change",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=True,
        llm_instructions={
            "when_to_use": (
                "Attach an iSCSI target to a Windows Server host (e.g. a SQL "
                "FCI shared disk). Recoverable. Each call "
                "waits until a person approves it. No CHAP "
                "in this cut. " + SSH_TRANSPORT_NOTE
            ),
            "parameter_hints": {
                "node_address": "Required. The target IQN.",
                "target_portal_address": "Optional. Target portal IP/DNS.",
                "is_persistent": "Optional bool; default true.",
            },
            "output_shape": (
                "{'node_address', 'action': 'connect', 'is_connected', "
                "'is_persistent', 'op_class': 'write'}."
            ),
        },
    ),
    WinsrvOp(
        op_id="winsrv.storage.disk.format",
        handler_attr="winsrv_disk_format",
        summary="Initialize + partition + format a raw disk (RAW-guarded).",
        description=(
            "Provisions disk ``disk_number`` into a volume: initializes it "
            "GPT (only when RAW), creates a ``-UseMaximumSize`` partition from "
            "unallocated space (with ``drive_letter`` or an auto-assigned "
            "letter), and formats that new volume (``NTFS`` default / ``ReFS``, "
            "optional ``label``). Non-destructive — it never removes an "
            "existing partition or its data. FAILS CLOSED on a non-RAW disk "
            "unless ``force=true``, which then only provisions the disk's free "
            "space (it does NOT wipe; a true wipe would be a separate "
            "``dangerous`` op). This is the SQL-FCI shared-disk provisioning step after "
            "``winsrv.storage.iscsi.connect``."
        ),
        parameter_schema={
            "type": "object",
            "properties": {
                "disk_number": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "The ``Get-Disk`` Number of the disk to provision.",
                },
                "drive_letter": {
                    "type": "string",
                    "pattern": "^[A-Za-z]$",
                    "description": "Optional drive letter to assign; omit to auto-assign.",
                },
                "filesystem": {
                    "type": "string",
                    "enum": sorted(_SUPPORTED_FILESYSTEMS),
                    "default": "NTFS",
                    "description": "File system: ``NTFS`` (default) or ``ReFS``.",
                },
                "label": {"type": "string", "description": "Optional volume label."},
                "force": {
                    "type": "boolean",
                    "description": (
                        "Allow provisioning on a disk that is already "
                        "initialized (non-RAW): a new volume is created from "
                        "the disk's UNALLOCATED space only — existing "
                        "partitions and their data are left intact (a full "
                        "disk fails). Default false, so a non-RAW disk is "
                        "refused. This never wipes; a data-destroying wipe "
                        "would be a separate dangerous op."
                    ),
                },
            },
            "required": ["disk_number"],
            "additionalProperties": False,
        },
        response_schema={
            "type": "object",
            "properties": {
                "disk_number": {"type": "integer"},
                "action": {"type": "string"},
                "drive_letter": {"type": ["string", "null"]},
                "filesystem": {"type": ["string", "null"]},
                "op_class": {"type": "string", "enum": ["write"]},
            },
            "required": ["disk_number", "action", "op_class"],
            "additionalProperties": True,
        },
        group_key="storage",
        tags=("write", "storage", "disk", "format"),
        safety_level="dangerous",
        requires_approval=True,
        effect="change",
        deletes=True,
        cannot_be_undone=True,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        llm_instructions={
            "when_to_use": (
                "Provision a newly-attached raw disk (e.g. after "
                "``winsrv.storage.iscsi.connect``) into a formatted volume. Non-destructive "
                "— only unallocated space becomes the new volume; existing "
                "partitions/data are untouched. Refuses a non-RAW disk unless "
                "force=true (which still only uses free space). " + SSH_TRANSPORT_NOTE
            ),
            "parameter_hints": {
                "disk_number": "Required. The Get-Disk Number.",
                "drive_letter": "Optional single letter; omit to auto-assign.",
                "filesystem": "Optional; NTFS (default) or ReFS.",
                "force": "Optional bool; required to reformat a non-RAW disk.",
            },
            "output_shape": (
                "{'disk_number', 'action': 'format', 'drive_letter', "
                "'filesystem', 'op_class': 'write'}."
            ),
        },
    ),
)


def _disk_format_sentence(params: Mapping[str, Any]) -> str:
    disk = params.get("disk_number")
    letter = params.get("drive_letter")
    letter_text = f"-DriveLetter {str(letter).upper()}" if letter else "-AssignDriveLetter"
    label = (
        f" -NewFileSystemLabel {ps_single_quote(str(params['label']))}"
        if params.get("label")
        else ""
    )
    raw_check = (
        "goes on also when the disk is not RAW (force=true)"
        if params.get("force") is True
        else "stops when the disk is not RAW"
    )
    filesystem = ps_single_quote(str(params.get("filesystem")))
    return (
        "MEHO checks the disk number, the file system and the drive letter. When a check "
        "fails, MEHO refuses the call and sends nothing. Otherwise it runs one PowerShell "
        f"script on the Windows server for disk {disk}. It {raw_check}; "
        "runs Initialize-Disk -PartitionStyle GPT when the disk is RAW; runs New-Partition "
        f"-UseMaximumSize {letter_text}; and runs Format-Volume -FileSystem "
        f"{filesystem}{label}. MEHO cannot undo this change."
    )


register_effect_sentence(
    "winsrv.storage.disk.format",
    _disk_format_sentence,
    defaults=lambda _params: {"filesystem": "NTFS", "force": False},
)
