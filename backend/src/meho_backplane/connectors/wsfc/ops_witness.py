# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""wsfc witness ops — ``get`` (safe) + ``set`` (dangerous).

The quorum witness is driven by ``Get-ClusterQuorum`` (read) and
``Set-ClusterQuorum`` (reconfigure) over the shared PowerShell-over-SSH
transport.

* ``wsfc.witness.get`` resolves the witness *resource* from
  ``Get-ClusterQuorum.QuorumResource`` and reads its online state via
  ``Get-ClusterResource`` — the dynamic signal a Sensor pins (``$.online``),
  load-bearing on a 2-node cluster where a downed witness is one node failure
  from quorum loss. A node-majority cluster has no witness, so ``online`` reads
  ``false`` there — pin this recipe only where a witness is expected.
* ``wsfc.witness.set`` reconfigures the witness (``dangerous``): a **disk**
  witness (``Set-ClusterQuorum -DiskWitness <resource>``), a **file-share**
  witness (``-FileShareWitness <UNC path>``), or **node majority / no witness**
  (``-NoWitness``). The cluster connects to the file share the caller gives,
  so ``path`` carries the caller-address marker and every call waits for a
  person's approval (:mod:`meho_backplane.operations.caller_address`).

Only a state MEHO can set again is replaced
-------------------------------------------

``wsfc.witness.set`` declares that it can be undone: calling it again with the
old values brings the old state back. That holds only when the state before the
change is one the operation's own options produce. These states are listed as
data in :data:`_STATES_MEHO_CAN_SET`, one entry per option of
:func:`_witness_clause`: the quorum mode together with the kind of the witness
resource. Before the change, the handler reads the current state with the
``wsfc.witness.get`` script. It sends the change only when that state is in the
list. Every other read stops the operation before any write: a cloud witness, a
quorum mode the operation cannot set (also with a known witness kind, for
example ``DiskOnly`` with a ``Physical Disk``), an empty answer, a missing
quorum mode, a missing or unknown witness kind, and a failed read. "No witness"
counts only together with the quorum mode ``NodeMajority``.

The change script checks the state again right before ``Set-ClusterQuorum``,
with a condition made from the same list (:func:`_last_check_condition`). When
the state is not in the list, it sends no ``Set-ClusterQuorum`` and answers
``{"refused": ...}``. When one of the two lookups of that check fails, the
script catches the error and also sends no ``Set-ClusterQuorum``.

Every stop before the write raises :exc:`WitnessChangeRefusedError`: a missing
or unknown argument, a refused or failed read, and a refused or failed last
check. Its message is one fixed sentence that says MEHO changed nothing, with a
short reason code. A failure after the change was sent keeps its own message.
The errors of the first read that the dispatcher answers by their type pass
unchanged (:data:`_DISPATCHER_ANSWERS`).

No cloud witness (deliberate)
-----------------------------

``Set-ClusterQuorum -CloudWitness`` needs ``-AccessKey`` (an Azure storage
account key). That secret would land in the ``-EncodedCommand`` script — a
violation of the shared transport's secret-hygiene contract (see
:mod:`~meho_backplane.connectors._shared.pwsh`, the same reason winsrv's
``iscsi.connect`` has no CHAP). A cloud witness is therefore out of scope for
this cut; a Vault-brokered flow (mint-and-stash, so no secret enters the
script) is a follow-up.

PowerShell injection safety
---------------------------

The operator-supplied disk-resource name / file-share path is interpolated only
inside a single-quoted PowerShell literal via
:func:`~meho_backplane.connectors._shared.pwsh.ps_single_quote`; ``witness_type``
is validated against a bounded enum before it selects a fixed cmdlet flag.

References
----------

* ``Get-ClusterQuorum`` / ``Set-ClusterQuorum`` / ``Get-ClusterResource``
  (FailoverClusters):
  https://learn.microsoft.com/en-us/powershell/module/failoverclusters/
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import hvac.exceptions

from meho_backplane.connectors._shared.pwsh import ps_single_quote, pwsh_run
from meho_backplane.connectors._shared.vault_creds import TargetSecretNotFoundError
from meho_backplane.connectors._shared.vcf_auth import ConnectorAuthError
from meho_backplane.connectors.base import ConnectorOwnMessage
from meho_backplane.connectors.wsfc.ops import SSH_TRANSPORT_NOTE, WsfcOp
from meho_backplane.operations.caller_address import CALLER_ADDRESS_MARKER

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.wsfc.connector import WsfcConnector

__all__ = [
    "WITNESS_OPS",
    "WitnessChangeRefusedError",
    "wsfc_witness_get",
    "wsfc_witness_set",
]

#: Resolve the witness resource from Get-ClusterQuorum and read its online
#: state. Constant script (no operator input). ``QuorumResource`` stringifies
#: to the resource name; ``Get-ClusterResource -Name`` then reads the state.
_WITNESS_GET_SCRIPT: str = (
    "$ErrorActionPreference = 'Stop'; "
    "$q = Get-ClusterQuorum; "
    '$wname = if ($q.QuorumResource) { "$($q.QuorumResource)" } else { $null }; '
    "$wstate = $null; $wtype = $null; $online = $false; "
    "if ($wname) { $r = Get-ClusterResource -Name $wname -ErrorAction SilentlyContinue; "
    'if ($r) { $wstate = "$($r.State)"; $wtype = "$($r.ResourceType)"; '
    "$online = (\"$($r.State)\" -eq 'Online') } }; "
    'ConvertTo-Json -Compress -InputObject @{ cluster = "$($q.Cluster)"; '
    'quorum_type = "$($q.QuorumType)"; witness_resource = $wname; '
    "witness_type = $wtype; witness_state = $wstate; online = $online }"
)

#: witness_type → the Set-ClusterQuorum flag it selects. ``disk`` /
#: ``file_share`` also consume an operator string (resource / path);
#: ``node_majority`` is a bare switch. Cloud witness is intentionally absent
#: (its access key cannot ride the transport — see the module docstring).
_WITNESS_TYPES: frozenset[str] = frozenset({"node_majority", "disk", "file_share"})

#: The states before the change that ``wsfc.witness.set`` can bring back by
#: itself: ``(quorum mode, kind of the witness resource)``. One entry per
#: option of :func:`_witness_clause`. ``Set-ClusterQuorum`` sets the quorum mode
#: named by the alias of each option (``-NoWitness`` = ``NodeMajority``,
#: ``-DiskWitness`` = ``NodeAndDiskMajority``, ``-FileShareWitness`` =
#: ``NodeAndFileShareMajority``). ``None`` as the kind means "no witness".
#: Names compare without regard to case, as PowerShell's ``-eq`` does.
_STATES_MEHO_CAN_SET: tuple[tuple[str, str | None], ...] = (
    ("NodeMajority", None),  # -NoWitness
    ("NodeAndDiskMajority", "Physical Disk"),  # -DiskWitness <resource>
    ("NodeAndFileShareMajority", "File Share Witness"),  # -FileShareWitness <path>
)

#: The one sentence of every stop before the write. ``{code}`` is a short
#: reason code from the list below; nothing else from the call goes in.
_NOTHING_CHANGED: str = (
    "MEHO changed nothing: wsfc.witness.set stopped before it sent a change "
    "to the quorum witness (reason: {code})."
)

#: The reason codes of :exc:`WitnessChangeRefusedError`.
REASON_READ_FAILED = "read-failed"
REASON_READ_EMPTY = "read-empty"
REASON_QUORUM_MODE_MISSING = "quorum-mode-missing"
REASON_WITNESS_MISSING = "witness-missing"
REASON_WITNESS_KIND_MISSING = "witness-kind-missing"
REASON_STATE_NOT_ALLOWED = "state-not-allowed"
REASON_LAST_CHECK = "last-check-refused"
REASON_LAST_CHECK_FAILED = "last-check-failed"
REASON_WITNESS_TYPE_UNKNOWN = "witness-type-unknown"
REASON_RESOURCE_MISSING = "resource-missing"
REASON_PATH_MISSING = "path-missing"

#: The errors of the first read that the dispatcher answers by their type:
#: the secret store refuses the read (``hvac.exceptions.Forbidden``, also its
#: subclass ``TargetSecretForbiddenError``), the sign-in to the target fails
#: (``ConnectorAuthError``), and the target has no secret
#: (``TargetSecretNotFoundError``). They pass unchanged, so the caller gets
#: the same answer as for any other operation. No change is sent either.
_DISPATCHER_ANSWERS: tuple[type[BaseException], ...] = (
    hvac.exceptions.Forbidden,
    ConnectorAuthError,
    TargetSecretNotFoundError,
)


class WitnessChangeRefusedError(ValueError, ConnectorOwnMessage):
    """``wsfc.witness.set`` stopped before the change; nothing was changed."""

    message_in_summary = True

    def __init__(self, code: str) -> None:
        super().__init__(_NOTHING_CHANGED.format(code=code))
        self.reason_code = code


def _state_is_allowed(quorum_mode: str, witness_kind: str | None) -> bool:
    """Return whether ``(quorum_mode, witness_kind)`` is in the list."""
    mode = quorum_mode.casefold()
    kind = None if witness_kind is None else witness_kind.casefold()
    return any(
        mode == allowed_mode.casefold()
        and kind == (None if allowed_kind is None else allowed_kind.casefold())
        for allowed_mode, allowed_kind in _STATES_MEHO_CAN_SET
    )


def _non_empty_text(value: Any) -> str | None:
    """Return *value* when it is a string with text, else ``None``."""
    return value if isinstance(value, str) and value.strip() else None


def _check_current_state(current: Any) -> None:
    """Raise unless *current* (the parsed first read) is in the list.

    Fails closed: every answer that does not confirm a listed state stops the
    change, with the reason code of the first thing that is wrong.
    """
    if not isinstance(current, dict) or not current:
        raise WitnessChangeRefusedError(REASON_READ_EMPTY)
    quorum_mode = _non_empty_text(current.get("quorum_type"))
    if quorum_mode is None:
        raise WitnessChangeRefusedError(REASON_QUORUM_MODE_MISSING)
    if "witness_resource" not in current:
        raise WitnessChangeRefusedError(REASON_WITNESS_MISSING)
    witness = current["witness_resource"]
    witness_kind: str | None = None
    if witness is not None:
        if _non_empty_text(witness) is None:
            raise WitnessChangeRefusedError(REASON_WITNESS_MISSING)
        witness_kind = _non_empty_text(current.get("witness_type"))
        if witness_kind is None:
            raise WitnessChangeRefusedError(REASON_WITNESS_KIND_MISSING)
    if not _state_is_allowed(quorum_mode, witness_kind):
        raise WitnessChangeRefusedError(REASON_STATE_NOT_ALLOWED)


def _last_check_condition() -> str:
    """Return the PowerShell condition that is true only for a listed state.

    Made from :data:`_STATES_MEHO_CAN_SET`, so the last check right before
    ``Set-ClusterQuorum`` uses the same list as the first read. ``$cqt`` is the
    quorum mode; ``$crt`` is the witness kind, ``$null`` only when there is no
    witness resource.
    """
    parts = []
    for mode, kind in _STATES_MEHO_CAN_SET:
        kind_test = "($null -eq $crt)" if kind is None else f"($crt -eq {ps_single_quote(kind)})"
        parts.append(f"(($cqt -eq {ps_single_quote(mode)}) -and {kind_test})")
    return " -or ".join(parts)


def _change_script(clause: str) -> str:
    """Return the change script: the last check, then ``Set-ClusterQuorum``.

    The last check has no path around it: an empty quorum answer gives an
    empty ``$cqt``, which is in no entry of the list, so the script answers
    ``{"refused": ...}`` and never runs ``Set-ClusterQuorum``. An error of
    the two lookups is caught, and the script answers
    ``{"refused": "last-check-failed"}``. The change and its readback are
    outside that ``try``.
    """
    return (
        "$ErrorActionPreference = 'Stop'; "
        "$cqt = $null; $crt = $null; $lookup_ok = $true; "
        "try { $cq = Get-ClusterQuorum; "
        '$cqt = "$($cq.QuorumType)"; '
        "if ($cq.QuorumResource) { "
        '$cr = Get-ClusterResource -Name "$($cq.QuorumResource)"; '
        '$crt = "$($cr.ResourceType)" } } catch { $lookup_ok = $false }; '
        "if (-not $lookup_ok) { "
        "ConvertTo-Json -Compress -InputObject @{ refused = "
        f"{ps_single_quote(REASON_LAST_CHECK_FAILED)} }} }} "
        f"elseif (-not ({_last_check_condition()})) {{ "
        "ConvertTo-Json -Compress -InputObject @{ refused = "
        f"{ps_single_quote(REASON_LAST_CHECK)} }} }} else {{ "
        f"Set-ClusterQuorum {clause} | Out-Null; "
        "$q = Get-ClusterQuorum; "
        "ConvertTo-Json -Compress -InputObject @{ ok = $true; "
        'quorum_type = "$($q.QuorumType)"; '
        'quorum_resource = if ($q.QuorumResource) { "$($q.QuorumResource)" } else { $null } } }'
    )


async def wsfc_witness_get(
    connector: WsfcConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``wsfc.witness.get`` — the witness resource + its online state.

    Returns ``{cluster, quorum_type, witness_resource, witness_type,
    witness_state, online}``. ``online`` is the boolean a Sensor pins
    (``$.online``); it is ``false`` when the cluster has no witness
    (node-majority).
    """
    del params
    payload = await pwsh_run(connector, target, _WITNESS_GET_SCRIPT, operator=operator)
    return payload if isinstance(payload, dict) else {"value": payload}


def _witness_clause(params: dict[str, Any]) -> str:
    """Return the validated ``Set-ClusterQuorum`` witness clause from *params*.

    A missing or unknown argument raises :exc:`WitnessChangeRefusedError`
    before the first request.
    """
    witness_type = params.get("witness_type")
    if witness_type not in _WITNESS_TYPES:
        raise WitnessChangeRefusedError(REASON_WITNESS_TYPE_UNKNOWN)
    if witness_type == "node_majority":
        return "-NoWitness"
    if witness_type == "disk":
        resource = _non_empty_text(params.get("resource"))
        if resource is None:
            raise WitnessChangeRefusedError(REASON_RESOURCE_MISSING)
        return f"-DiskWitness {ps_single_quote(resource)}"
    # file_share
    path = _non_empty_text(params.get("path"))
    if path is None:
        raise WitnessChangeRefusedError(REASON_PATH_MISSING)
    return f"-FileShareWitness {ps_single_quote(path)}"


async def wsfc_witness_set(
    connector: WsfcConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``wsfc.witness.set`` (dangerous) — reconfigure the quorum witness.

    ``witness_type`` selects the witness model: ``disk`` (needs ``resource``),
    ``file_share`` (needs ``path``), or ``node_majority`` (no witness). Reads
    back the resulting quorum model. No cloud witness (see the module
    docstring).

    Two requests: first the read of the current state, then the change
    script. ``Set-ClusterQuorum`` runs only when both checks find a state of
    :data:`_STATES_MEHO_CAN_SET`; else :exc:`WitnessChangeRefusedError` (see
    the module docstring).
    """
    clause = _witness_clause(params)
    try:
        current = await pwsh_run(connector, target, _WITNESS_GET_SCRIPT, operator=operator)
    except _DISPATCHER_ANSWERS:
        raise
    except Exception as exc:  # any other failed read stops the change before a write
        raise WitnessChangeRefusedError(REASON_READ_FAILED) from exc
    _check_current_state(current)
    payload = await pwsh_run(connector, target, _change_script(clause), operator=operator)
    if isinstance(payload, dict) and "refused" in payload:
        failed = payload["refused"] == REASON_LAST_CHECK_FAILED
        raise WitnessChangeRefusedError(REASON_LAST_CHECK_FAILED if failed else REASON_LAST_CHECK)
    data = payload if isinstance(payload, dict) else {}
    return {
        "action": "set",
        "witness_type": params["witness_type"],
        "quorum_type": data.get("quorum_type"),
        "quorum_resource": data.get("quorum_resource"),
        "op_class": "write",
    }


WITNESS_OPS: tuple[WsfcOp, ...] = (
    WsfcOp(
        op_id="wsfc.witness.get",
        handler_attr="wsfc_witness_get",
        summary="Read the quorum witness resource + its online state.",
        description=(
            "Resolves the witness resource from ``Get-ClusterQuorum`` and reads "
            "its online state via ``Get-ClusterResource``. Returns "
            "``{cluster, quorum_type, witness_resource, witness_type, "
            "witness_state, online}``. Read-only — the ``online`` boolean is "
            "the op a Sensor pins to watch witness reachability (load-bearing "
            "on a 2-node cluster). A node-majority cluster has no witness, so "
            "``online`` reads ``false`` there."
        ),
        parameter_schema={"type": "object", "properties": {}, "additionalProperties": False},
        response_schema={
            "type": "object",
            "properties": {
                "cluster": {"type": ["string", "null"]},
                "quorum_type": {"type": ["string", "null"]},
                "witness_resource": {"type": ["string", "null"]},
                "witness_type": {"type": ["string", "null"]},
                "witness_state": {"type": ["string", "null"]},
                "online": {"type": "boolean"},
            },
            "additionalProperties": True,
        },
        group_key="witness",
        tags=("read-only", "witness", "quorum"),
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
            "when_to_use": (
                "Call to check the quorum witness — which resource is the "
                "witness and whether it is Online. Read-only; the sensor op "
                "for witness reachability. " + SSH_TRANSPORT_NOTE
            ),
            "parameter_hints": {},
            "output_shape": (
                "{'cluster', 'quorum_type', 'witness_resource', 'witness_type', "
                "'witness_state', 'online': <bool>}."
            ),
        },
    ),
    WsfcOp(
        op_id="wsfc.witness.set",
        handler_attr="wsfc_witness_set",
        summary="Reconfigure the quorum witness via ``Set-ClusterQuorum``.",
        description=(
            "Reconfigures the cluster quorum witness. ``witness_type`` selects "
            "the model: ``disk`` (``-DiskWitness <resource>``, needs "
            "``resource``), ``file_share`` (``-FileShareWitness <UNC path>``, "
            "needs ``path``), or ``node_majority`` (``-NoWitness``). No cloud "
            "witness — its access key cannot ride the pwsh transport (a "
            "Vault-brokered flow is a follow-up). A quorum reconfiguration."
        ),
        parameter_schema={
            "type": "object",
            "properties": {
                "witness_type": {
                    "type": "string",
                    "enum": sorted(_WITNESS_TYPES),
                    "description": "The witness model: disk / file_share / node_majority.",
                },
                "resource": {
                    "type": "string",
                    "description": "Disk resource name (required for ``witness_type='disk'``).",
                },
                "path": {
                    "type": "string",
                    CALLER_ADDRESS_MARKER: True,
                    "description": "UNC share path (required for ``witness_type='file_share'``).",
                },
            },
            "required": ["witness_type"],
            "additionalProperties": False,
        },
        response_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "witness_type": {"type": "string"},
                "quorum_type": {"type": ["string", "null"]},
                "quorum_resource": {"type": ["string", "null"]},
                "op_class": {"type": "string", "enum": ["write"]},
            },
            "required": ["action", "witness_type", "op_class"],
            "additionalProperties": True,
        },
        group_key="witness",
        tags=("write", "witness", "quorum"),
        safety_level="dangerous",
        requires_approval=True,
        effect="change",
        deletes=True,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=True,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=True,
        llm_instructions={
            "when_to_use": (
                "Reconfigure the quorum witness (disk / file-share / node "
                "majority). Each call waits "
                "until a person approves it. No cloud "
                "witness in this cut. " + SSH_TRANSPORT_NOTE
            ),
            "parameter_hints": {
                "witness_type": "Required. disk / file_share / node_majority.",
                "resource": "Disk resource name (for witness_type=disk).",
                "path": "UNC share path (for witness_type=file_share).",
            },
            "output_shape": (
                "{'action': 'set', 'witness_type', 'quorum_type', "
                "'quorum_resource', 'op_class': 'write'}."
            ),
        },
    ),
)
