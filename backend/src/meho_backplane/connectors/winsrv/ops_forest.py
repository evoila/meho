# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""winsrv forest ops: make a server the first domain controller of a new forest.

* ``winsrv.forest.status`` (safe): is the server a domain controller, and does
  its directory answer. It is the read that follows ``forest.create``.
* ``winsrv.forest.create`` (destructive, a person approves): ``Install-ADDSForest``.

``forest.create`` works in steps, each its own run on the server:

1. Read the server. It is already a domain controller of the asked domain:
   nothing to do. It belongs to another domain, or the role is not installed:
   refused, and nothing was changed.
2. ``Test-ADDSForestInstallation``, Microsoft's own check of the inputs and the
   server. A failed check stops here, and nothing was changed.
3. ``Install-ADDSForest -NoRebootOnCompletion``, then ``shutdown /r``. Without
   that switch the cmdlet restarts the server "regardless of success or
   failure". MEHO schedules the restart only after a good answer.

The call returns when the restart is scheduled. The outcome is ``restarting``,
never "done": ``forest.status`` says when the directory answers.

The recovery password (DSRM) is never an input. ``recovery_password_ref``
names it in the secret store. MEHO reads it when the approved call runs and
sends it on standard input, base64-encoded, never in the script or on the
command line. The server's own error text can repeat an input, so the scripts
return only whether a step worked, and MEHO's error names the server's log.

https://learn.microsoft.com/en-us/powershell/module/addsdeployment/install-addsforest
https://learn.microsoft.com/en-us/powershell/module/addsdeployment/test-addsforestinstallation
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import asyncssh

from meho_backplane.connectors._shared.pwsh import PwshRunError, ps_single_quote, pwsh_run
from meho_backplane.connectors._shared.vault_creds import (
    load_param_secret_data,
    strip_credential_value,
)
from meho_backplane.connectors.base import ConnectorInvalidParamsError, ConnectorOwnMessage
from meho_backplane.connectors.winsrv.ops import SSH_TRANSPORT_NOTE, WinsrvOp
from meho_backplane.operations._preview import PreviewContext, register_preview_builder

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.winsrv.connector import WinsrvConnector

__all__ = [
    "CREATE_OP_ID",
    "FOREST_OPS",
    "STATUS_OP_ID",
    "ForestCreateError",
    "winsrv_forest_create",
    "winsrv_forest_status",
]

CREATE_OP_ID: Final[str] = "winsrv.forest.create"
STATUS_OP_ID: Final[str] = "winsrv.forest.status"

#: A DNS domain name of two or more labels. Microsoft allows 64 characters
#: for a domain name, because the name is part of the SYSVOL paths.
DOMAIN_PATTERN: Final[str] = (
    r"^(?=.{3,64}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)
NETBIOS_PATTERN: Final[str] = r"^(?=.*[A-Za-z])[A-Za-z0-9](?:[A-Za-z0-9-]{0,13}[A-Za-z0-9])?$"
REF_PATTERN: Final[str] = r"^[^#\s]+#[^#\s]+$"

_CHECK_TIMEOUT_SECONDS: Final[float] = 300.0
_INSTALL_TIMEOUT_SECONDS: Final[float] = 1500.0
_RESTART_DELAY_SECONDS: Final[int] = 15

#: ``Win32_ComputerSystem.DomainRole``.
_ROLES: Final[tuple[str, ...]] = (
    "standalone_workstation",
    "member_workstation",
    "standalone_server",
    "member_server",
    "backup_domain_controller",
    "primary_domain_controller",
)
_FIRST_DC_ROLE: Final[int] = 4

#: The services of a working domain controller.
_SERVICES: Final[tuple[str, ...]] = ("NTDS", "ADWS", "Netlogon", "DNS")

#: One read. The forest is asked only on a domain controller, and a forest that
#: does not answer yet is an answer (``forest = $null``), not an error.
_STATUS_SCRIPT: Final[str] = (
    "$ErrorActionPreference = 'Stop'; "
    "$cs = Get-CimInstance -ClassName Win32_ComputerSystem; "
    "$svc = @{}; "
    "Get-Service | Where-Object { @('NTDS','ADWS','Netlogon','DNS') -contains $_.Name } | "
    "ForEach-Object { $svc[$_.Name] = $_.Status.ToString() }; "
    "$sysvol = $false; $forest = $null; "
    "if ($cs.DomainRole -ge 4) { "
    "$n = Get-ItemProperty -LiteralPath "
    "'HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Netlogon\\Parameters'; "
    "$sysvol = ($n.SysvolReady -eq 1); "
    "try { $f = Get-ADForest -Server 'localhost'; "
    "$forest = @{ root_domain = [string]$f.RootDomain; mode = [string]$f.ForestMode } } "
    "catch { $forest = $null } }; "
    "ConvertTo-Json -Compress -Depth 4 -InputObject @{ "
    "computer_name = [string]$cs.Name; "
    "domain_role = [int]$cs.DomainRole; "
    "part_of_domain = [bool]$cs.PartOfDomain; "
    "domain = [string]$cs.Domain; "
    "role_installed = [bool](Get-Module -ListAvailable -Name ADDSDeployment); "
    "services = $svc; sysvol_ready = $sysvol; forest = $forest }"
)

#: Reads the password from standard input into ``$p``.
_READ_PASSWORD: Final[str] = (
    "$ErrorActionPreference = 'Stop'; "
    "$b = @($input)[0]; "
    "if (-not $b) { throw 'No password arrived on standard input.' }; "
    "$p = ConvertTo-SecureString -AsPlainText -Force -String "
    "([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($b))); "
    "Remove-Variable -Name b; "
)

#: Runs ``$run`` and says only whether it worked. No text of the server.
_ANSWER: Final[str] = (
    "try { $r = @(& $run); "
    "$bad = @($r | Where-Object { $_.Status.ToString() -ne 'Success' }); "
    "$ok = ($r.Count -gt 0) -and ($bad.Count -eq 0) } "
    "catch { $ok = $false }; "
)

_READ_THE_LOG: Final[str] = (
    "A person can read the reason on the server in C:\\Windows\\debug\\dcpromo.log, or run "
    "Test-ADDSForestInstallation there."
)
_LOOK_FIRST: Final[str] = f"Call {STATUS_OP_ID} and look at the server before you call this again."


class ForestCreateError(ConnectorOwnMessage, ValueError):
    """The new forest was not made, or MEHO cannot tell. The text says which.

    Each message is a fixed sentence of MEHO, with no server text and no input.
    ``remediation`` is the next step, also a fixed sentence.
    """

    def __init__(self, message: str, *, remediation: str | None = None) -> None:
        super().__init__(message)
        self.remediation = remediation


@dataclass(frozen=True, slots=True)
class _RefTarget:
    """Points the secret read at the reference of the call, not at the target's own login."""

    name: str
    host: str
    secret_ref: str


@dataclass(frozen=True, slots=True)
class _Request:
    """The checked inputs of one ``forest.create`` call."""

    domain: str
    netbios: str
    path: str
    field: str


def _checked(params: dict[str, Any]) -> _Request:
    """Check the inputs. The error never repeats a value: it could be a password."""

    def text(name: str, pattern: str, rule: str) -> str:
        value = params.get(name)
        if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
            raise ConnectorInvalidParamsError(f"{name} must be {rule}", param=name)
        return value

    domain = text("domain_name", DOMAIN_PATTERN, "a DNS name such as <name>.<domain>")
    netbios = text("netbios_name", NETBIOS_PATTERN, "1 to 15 letters, digits and hyphens")
    ref = text("recovery_password_ref", REF_PATTERN, "one '<vault-path>#<field>' reference")
    path, _, field = ref.partition("#")
    return _Request(domain=domain, netbios=netbios.upper(), path=path, field=field)


async def _read_status(
    connector: WinsrvConnector, target: Any, operator: Operator | None
) -> dict[str, Any]:
    """The server's answer to :data:`_STATUS_SCRIPT`; an answer MEHO cannot read is an error."""
    answer = await pwsh_run(connector, target, _STATUS_SCRIPT, operator=operator, timeout=90.0)
    role = answer.get("domain_role") if isinstance(answer, dict) else None
    if not isinstance(role, int) or isinstance(role, bool) or not 0 <= role < len(_ROLES):
        raise ForestCreateError("The server did not say what its role in a domain is.")
    return dict(answer)


async def winsrv_forest_status(
    connector: WinsrvConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``winsrv.forest.status``.

    A server that does not answer gives ``reachable: false``: that is normal
    while it restarts. A refused login is still an error.
    """
    del params
    try:
        answer = await _read_status(connector, target, operator)
    except (TimeoutError, OSError, asyncssh.ConnectionLost):
        return {"reachable": False, "ready": False, "is_domain_controller": None}
    role: int = answer["domain_role"]
    raw_services = answer.get("services")
    running = raw_services if isinstance(raw_services, dict) else {}
    services = {name: running.get(name) for name in _SERVICES}
    raw_forest = answer.get("forest")
    forest = raw_forest if isinstance(raw_forest, dict) else {}
    is_dc = role >= _FIRST_DC_ROLE
    sysvol_ready = answer.get("sysvol_ready") is True
    needed = (services[name] == "Running" for name in ("NTDS", "ADWS", "Netlogon"))
    return {
        "reachable": True,
        "ready": is_dc and sysvol_ready and bool(forest.get("root_domain")) and all(needed),
        "is_domain_controller": is_dc,
        "computer_name": answer.get("computer_name"),
        "role": _ROLES[role],
        "domain": answer.get("domain") if answer.get("part_of_domain") is True else None,
        "forest_root_domain": forest.get("root_domain") or None,
        "forest_mode": forest.get("mode") or None,
        "role_installed": answer.get("role_installed") is True,
        "sysvol_ready": sysvol_ready,
        "services": services,
    }


async def _read_password(target: Any, operator: Operator | None, request: _Request) -> str:
    """Read the recovery password under the caller's own rights."""
    param = "recovery_password_ref"
    if operator is None:
        raise ConnectorInvalidParamsError(f"{param} needs the login of a person", param=param)
    data = await load_param_secret_data(
        _RefTarget(
            name=str(getattr(target, "name", "")),
            host=str(getattr(target, "host", "")),
            secret_ref=request.path,
        ),
        operator,
        param=param,
    )
    raw = data.get(request.field)
    value = strip_credential_value(raw) if isinstance(raw, str) else ""
    if not value:
        raise ConnectorInvalidParamsError(
            f"the secret of {param} has no text under its field", param=param
        )
    return value


def _forest_args(request: _Request) -> str:
    """The same arguments for the check and for the install."""
    return (
        "@{ "
        f"DomainName = {ps_single_quote(request.domain)}; "
        f"DomainNetbiosName = {ps_single_quote(request.netbios)}; "
        "InstallDns = $true; CreateDnsDelegation = $false; "
        "SafeModeAdministratorPassword = $p; "
        "NoRebootOnCompletion = $true; Force = $true; WarningAction = 'SilentlyContinue' }"
    )


def check_script(request: _Request) -> str:
    """``Test-ADDSForestInstallation`` with the arguments of the install."""
    return (
        f"{_READ_PASSWORD}$a = {_forest_args(request)}; "
        "$run = { Test-ADDSForestInstallation @a }; "
        f"{_ANSWER}ConvertTo-Json -Compress -InputObject @{{ ok = $ok }}"
    )


def install_script(request: _Request) -> str:
    """``Install-ADDSForest``, and the restart when it worked."""
    return (
        f"{_READ_PASSWORD}$a = {_forest_args(request)}; "
        "$run = { Install-ADDSForest @a }; "
        f"{_ANSWER}$restart = $false; "
        f"if ($ok) {{ & shutdown.exe /r /t {_RESTART_DELAY_SECONDS} | Out-Null; "
        "$restart = ($LASTEXITCODE -eq 0) }; "
        "ConvertTo-Json -Compress -InputObject "
        "@{ ok = $ok; restart = $restart }"
    )


def _refuse_wrong_server(status: dict[str, Any], request: _Request) -> bool:
    """True when the forest is already there. Raises when it cannot be made here."""
    domain = str(status.get("domain") or "")
    if status["domain_role"] >= _FIRST_DC_ROLE:
        if domain.lower() == request.domain.lower():
            return True
        raise ForestCreateError(
            "The server is already a domain controller of another domain. Nothing was changed."
        )
    if status.get("part_of_domain") is not False:
        raise ForestCreateError("The server is a member of a domain. Nothing was changed.")
    if status.get("role_installed") is not True:
        raise ForestCreateError(
            "The role AD-Domain-Services is not installed. Install it with "
            "winsrv.feature.install first. Nothing was changed."
        )
    return False


async def winsrv_forest_create(
    connector: WinsrvConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``winsrv.forest.create``. Runs only after a person approved the call."""
    request = _checked(params)
    result = {
        "domain_name": request.domain,
        "netbios_name": request.netbios,
        "status_operation": STATUS_OP_ID,
        "op_class": "write",
    }
    if _refuse_wrong_server(await _read_status(connector, target, operator), request):
        return {**result, "outcome": "already_done", "restart_in_seconds": None}

    password = await _read_password(target, operator, request)
    stdin = base64.b64encode(password.encode()).decode() + "\n"
    checked = await pwsh_run(
        connector,
        target,
        check_script(request),
        operator=operator,
        timeout=_CHECK_TIMEOUT_SECONDS,
        stdin=stdin,
    )
    if not isinstance(checked, dict) or checked.get("ok") is not True:
        raise ForestCreateError(
            "The check of the server before the install failed. Nothing was changed.",
            remediation=_READ_THE_LOG,
        )
    try:
        done = await pwsh_run(
            connector,
            target,
            install_script(request),
            operator=operator,
            timeout=_INSTALL_TIMEOUT_SECONDS,
            stdin=stdin,
        )
    except (TimeoutError, OSError, asyncssh.Error, PwshRunError) as exc:
        raise ForestCreateError(
            "MEHO lost the server's answer during the install, so the forest may exist or not.",
            remediation=_LOOK_FIRST,
        ) from exc
    if not isinstance(done, dict) or done.get("ok") is not True:
        raise ForestCreateError(
            "Install-ADDSForest failed. It can leave the server half changed.",
            remediation=f"{_LOOK_FIRST} {_READ_THE_LOG}",
        )
    if done.get("restart") is not True:
        return {**result, "outcome": "restart_needed", "restart_in_seconds": None}
    return {**result, "outcome": "restarting", "restart_in_seconds": _RESTART_DELAY_SECONDS}


async def _forest_create_preview(ctx: PreviewContext) -> dict[str, Any] | None:
    """What the approver reads: the server as it is now, and what the forest changes on it.

    Reads the server, never the secret. A server MEHO cannot read, or that
    cannot take the forest, raises: such a call does not wait for approval.
    """
    from meho_backplane.connectors.winsrv.connector import WinsrvConnector

    if not isinstance(ctx.connector_instance, WinsrvConnector) or ctx.target is None:
        return None
    request = _checked(ctx.params)
    status = await _read_status(ctx.connector_instance, ctx.target, ctx.operator)
    if _refuse_wrong_server(status, request):
        raise ForestCreateError("The server is already a domain controller of this domain.")
    return {
        "recovery_password_ref": f"{request.path}#{request.field}",
        "blast_radius": {
            "object": {
                "kind": "windows_server",
                "target": getattr(ctx.target, "name", None),
                "computer_name": status.get("computer_name"),
                "new_forest": request.domain,
                "netbios_name": request.netbios,
            },
            "children": [
                {"kind": "local_accounts", "effect": "the local accounts become domain accounts"},
                {"kind": "dns_server", "effect": "the server becomes a DNS server and uses itself"},
                {"kind": "restart", "effect": "the server restarts and is away for some minutes"},
            ],
            "irreversibility": "permanent",
        },
    }


register_preview_builder(CREATE_OP_ID, _forest_create_preview, blast_radius=True)


def _field(kind: str | list[str], description: str) -> dict[str, Any]:
    return {"type": kind, "description": description}


FOREST_OPS: tuple[WinsrvOp, ...] = (
    WinsrvOp(
        op_id=STATUS_OP_ID,
        handler_attr="winsrv_forest_status",
        summary="Read whether the server is a domain controller and its directory answers.",
        description=(
            "Reads the server's role in a domain, the directory services, SYSVOL and the "
            "forest. ready is true when all of them work. A server that does not answer, "
            "for example during its restart, gives reachable false. Read-only."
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
                "reachable": _field("boolean", "False when the server did not answer."),
                "ready": _field("boolean", "True when the domain controller works."),
                "is_domain_controller": _field(
                    ["boolean", "null"], "Null when the server did not answer."
                ),
                "computer_name": _field(["string", "null"], "The name of the server."),
                "role": {"type": "string", "enum": list(_ROLES), "description": "Its domain role."},
                "domain": _field(["string", "null"], "Its domain. Null when it is in none."),
                "forest_root_domain": _field(
                    ["string", "null"], "Null when the directory does not answer."
                ),
                "forest_mode": _field(["string", "null"], "The forest functional level."),
                "role_installed": _field("boolean", "AD-Domain-Services is installed."),
                "sysvol_ready": _field("boolean", "The SYSVOL share is ready."),
                "services": {
                    "type": "object",
                    "description": "The state of each service. Null when it is not installed.",
                    "additionalProperties": {"type": ["string", "null"]},
                },
            },
            "required": ["reachable", "ready", "is_domain_controller"],
            "additionalProperties": False,
        },
        group_key="forest",
        tags=("read-only", "active-directory", "forest"),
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
                "Call after winsrv.forest.create, until ready is true. " + SSH_TRANSPORT_NOTE
            ),
            "parameter_hints": {},
            "output_shape": (
                "{reachable, ready, is_domain_controller, computer_name, role, domain, "
                "forest_root_domain, forest_mode, role_installed, sysvol_ready, services}. Only "
                "the first three when reachable is false."
            ),
            "next_step": (
                "Not ready yet: wait a minute and read again. A restart takes 5 to 15 minutes. "
                "Ready: register the server as an msad target too."
            ),
        },
    ),
    WinsrvOp(
        op_id=CREATE_OP_ID,
        handler_attr="winsrv_forest_create",
        summary="Make the server the first domain controller of a new Active Directory forest.",
        description=(
            "Checks the server, runs Install-ADDSForest with a DNS server, and restarts the "
            "server. The recovery password comes from the secret store. It cannot be undone, "
            "so a person previews and approves it. Takes several minutes."
        ),
        parameter_schema={
            "type": "object",
            "properties": {
                "domain_name": {
                    "type": "string",
                    "pattern": DOMAIN_PATTERN,
                    "description": "The DNS name of the new domain. It cannot be changed later.",
                },
                "netbios_name": {
                    "type": "string",
                    "pattern": NETBIOS_PATTERN,
                    "description": "The short name of the domain, 15 characters at most.",
                },
                "recovery_password_ref": {
                    "x-meho-secret-ref": True,
                    "type": "string",
                    "pattern": REF_PATTERN,
                    "description": (
                        "Where the directory recovery (DSRM) password is in the secret store: "
                        "'<vault-path>#<field>'. Never the password itself."
                    ),
                },
            },
            "required": ["domain_name", "netbios_name", "recovery_password_ref"],
            "additionalProperties": False,
            "examples": [
                {
                    "domain_name": "ad.example.test",
                    "netbios_name": "EXAMPLE",
                    "recovery_password_ref": "<vault-path>#<field>",
                }
            ],
        },
        response_schema={
            "type": "object",
            "properties": {
                "outcome": {
                    "type": "string",
                    "enum": ["restarting", "restart_needed", "already_done"],
                    "description": (
                        "restarting: installed, the server restarts now. restart_needed: "
                        "installed, but MEHO could not start the restart. already_done: the "
                        "server was a domain controller of this domain, nothing was changed."
                    ),
                },
                "domain_name": _field("string", "The DNS name of the domain."),
                "netbios_name": _field("string", "The short name of the domain."),
                "restart_in_seconds": _field(["integer", "null"], "When the restart begins."),
                "status_operation": _field("string", "The read that says when it is ready."),
                "op_class": {"type": "string", "enum": ["write"], "description": "Always write."},
            },
            "required": ["outcome", "domain_name", "netbios_name", "status_operation", "op_class"],
            "additionalProperties": False,
        },
        group_key="forest",
        tags=("write", "active-directory", "forest", "credential"),
        safety_level="destructive",
        requires_approval=True,
        effect="change",
        deletes=False,
        cannot_be_undone=True,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=True,
        credential="write",
        changes_rights=True,
        caller_address=False,
        hard_to_undo="overwrites",
        llm_instructions={
            "when_to_call": (
                "Call to build the first domain controller of a new forest. Not for a second "
                "controller of an existing domain. " + SSH_TRANSPORT_NOTE
            ),
            "preconditions": (
                "The server has its final name and a fixed address, and is in no domain. The "
                "role AD-Domain-Services is installed (winsrv.feature.install). The recovery "
                "password is in the secret store. A person previews and approves the call."
            ),
            "parameter_hints": {
                "domain_name": "Required. It cannot be changed later.",
                "netbios_name": "Required. Often the first part of domain_name.",
                "recovery_password_ref": "Required. '<vault-path>#<field>'.",
            },
            "output_shape": (
                "{outcome: restarting | restart_needed | already_done, domain_name, "
                "netbios_name, restart_in_seconds, status_operation, op_class}."
            ),
            "next_step": (
                "Call winsrv.forest.status until ready is true. For restart_needed call "
                "winsrv.power.reboot first. The local Administrator is now the domain's "
                "Administrator, with the same password."
            ),
        },
    ),
)
