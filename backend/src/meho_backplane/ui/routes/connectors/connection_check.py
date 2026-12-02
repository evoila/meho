# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The "Test connection" check of a target: three steps, each ok or failed.

The button on the target page runs, in this order, and stops at the first
step that fails:

1. **Credential.** MEHO sends the target's own ``secret_ref`` once more
   through :func:`~meho_backplane.api.v1.targets.update_target` (the
   documented way to make MEHO sign in again: connectors drop what they keep
   for the target). Then it reads the metadata of the secret
   (``vault.kv.versions``, no value). No stored credential stops the check.
2. **Product and version.** The probe of the target
   (:func:`~meho_backplane.api.v1.targets.probe_and_store_fingerprint`). It
   stores the detected product and version, as the re-probe button does.
3. **A first read.** The connector's ``test_operation``, run on the target
   through :func:`~meho_backplane.operations.meta_tools.call_operation`, like
   the Operations page runs an operation. A connector with no test read gets
   a short list of its enabled ``safe`` reads that need no input; the person
   picks one.

Every failure says what happened in plain words and what to do. Texts that
MEHO already has are reused. The answer never holds a value of the
credential and never the raw text of the system.

Steps 1 and 2 share one transaction that the caller opens. Step 3 runs after
it, so the dispatcher reads the stored product and version.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Final, Literal

import httpx
import structlog
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.api.v1.targets import probe_and_store_fingerprint, update_target
from meho_backplane.auth.operator import Operator
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
)
from meho_backplane.connectors.resolver import resolve_connector_or_label
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations._errors_target_secret import target_secret_error_detail
from meho_backplane.operations._lookup import enabled_for_tenant_clause, parse_connector_id
from meho_backplane.operations.connector_declaration_check import _empty_call_problems
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.targets.schemas import TargetUpdate
from meho_backplane.targets.ssrf_guard import TargetDestinationBlockedError
from meho_backplane.ui.routes.connectors.credential_plan import (
    StoredStatus,
    plan_credential_card,
    read_stored_status,
)
from meho_backplane.ui.routes.connectors.detail import _build_connector_id
from meho_backplane.ui.routes.vault.routes import _vault_connector_id

__all__ = [
    "CheckResult",
    "ReadChoice",
    "Step",
    "check_credential_and_product",
    "pick_read",
    "run_test_read",
    "safe_reads_without_input",
]

_log = structlog.get_logger(__name__)

StepState = Literal["ok", "failed", "not_run"]

#: The most reads the picker lists, and the most rows looked at to find them.
_MAX_CHOICES: Final[int] = 25
_MAX_ROWS_SCANNED: Final[int] = 500

_PICK_HINT: Final[str] = "Pick one of the reads below. MEHO runs it on this target."


@dataclass(frozen=True)
class Step:
    """One step of the check, as the page shows it."""

    title: str
    state: StepState
    text: str = ""
    todo: str = ""


@dataclass(frozen=True)
class ReadChoice:
    """A ``safe`` read that needs no input, offered when the connector names none."""

    op_id: str
    summary: str


@dataclass
class CheckResult:
    """Everything the page needs to show the result of the check."""

    target_name: str
    steps: list[Step] = field(default_factory=list)
    #: The answer of the test read, shown by the shared result fragment.
    envelope: dict[str, Any] | None = None
    #: Reads to pick from, when the connector names no test read.
    choices: list[ReadChoice] = field(default_factory=list)
    #: The connector has no read to test with (step 3 says so).
    no_read: bool = False


def _not_run(title: str) -> Step:
    return Step(title=title, state="not_run", text="Not run: an earlier step failed.")


_TITLE_CREDENTIAL: Final[str] = "Credential"
_TITLE_PRODUCT: Final[str] = "Product and version"
_TITLE_READ: Final[str] = "First read"


def _detail_message(detail: Any) -> str | None:
    """The sentence of an HTTP error detail that MEHO wrote, if there is one."""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, dict):
        message = detail.get("message")
        if isinstance(message, str):
            return message
    return None


def _secret_failure(
    exc: TargetSecretNotFoundError | TargetSecretForbiddenError, op: Operator
) -> Step:
    detail = target_secret_error_detail(exc, tenant_id=op.tenant_id)
    return Step(
        title=_TITLE_PRODUCT,
        state="failed",
        text=str(detail["message"]),
    )


# ---------------------------------------------------------------------------
# Step 1: credential
# ---------------------------------------------------------------------------


def _stored_step(stored: StoredStatus, path: str) -> Step:
    if stored.state == "stored":
        when = f", changed {stored.changed_at}" if stored.changed_at else ""
        return Step(
            _TITLE_CREDENTIAL,
            "ok",
            f"A credential is stored at {path} (version {stored.version}{when}).",
        )
    if stored.state == "none":
        return Step(
            _TITLE_CREDENTIAL,
            "failed",
            f"No credential is stored at {path}.",
            "Store one in the Credential card on this page, then test again.",
        )
    code = ((stored.envelope or {}).get("extras") or {}).get("error_code")
    if code == "connector_vault_forbidden":
        return Step(
            _TITLE_CREDENTIAL,
            "failed",
            f"The secret store refused MEHO the read of {path}.",
            "Check that the login MEHO uses for the secret store may read this path.",
        )
    return Step(
        _TITLE_CREDENTIAL,
        "failed",
        f"MEHO could not read the details of the credential at {path}.",
        "Check that the secret store is reachable, then test again.",
    )


async def _check_credential(session: AsyncSession, operator: Operator, target: TargetORM) -> Step:
    plan = await plan_credential_card(operator, target)
    if plan.state == "no_credential":
        return Step(_TITLE_CREDENTIAL, "ok", "This connector needs no credential.")
    secret_ref = (target.secret_ref or "").strip()
    if not secret_ref:
        return Step(
            _TITLE_CREDENTIAL,
            "failed",
            "This target has no credential stored: it has no secret path.",
            "Store a credential in the Credential card, or set a secret path on the target.",
        )
    # The same secret_ref again: connectors drop the logins they keep, so the
    # next sign-in reads the newest credential.
    try:
        await update_target(target.name, TargetUpdate(secret_ref=secret_ref), operator, session)
    except HTTPException as exc:
        text = _detail_message(exc.detail) or "MEHO could not refresh the target's login."
        return Step(_TITLE_CREDENTIAL, "failed", text)
    if plan.store == "vault":
        connector_id = await _vault_connector_id(operator)
        stored = await read_stored_status(operator, connector_id, plan.mount, plan.path)
        return _stored_step(stored, f"{plan.mount}/{plan.path}")
    return Step(
        _TITLE_CREDENTIAL,
        "ok",
        "MEHO will sign in again with the newest credential. This install keeps the "
        "credential outside Vault, so the read in step 3 shows whether it exists.",
    )


# ---------------------------------------------------------------------------
# Step 2: product and version
# ---------------------------------------------------------------------------


def _login_refused(cause: BaseException | None, class_name: str) -> bool:
    if isinstance(cause, httpx.HTTPStatusError):
        return cause.response.status_code in (401, 403)
    lowered = class_name.lower()
    return any(word in lowered for word in ("auth", "login", "unauthorized", "forbidden"))


def _probe_http_failure(exc: HTTPException) -> str:
    """Plain words for a probe that failed with an HTTP error."""
    detail = exc.detail
    cause = exc.__cause__
    if exc.status_code == 500 and isinstance(detail, dict):
        class_name = str(detail.get("exception_class", ""))
        if isinstance(cause, TargetDestinationBlockedError):
            return f"MEHO did not call the address. {cause} Nothing was probed."
        if isinstance(cause, httpx.TransportError | OSError):
            return (
                "MEHO could not reach the system at this address. Check the host, the port "
                "and the network, then test again."
            )
        if _login_refused(cause, class_name):
            return (
                "The system refused the login. Check the credential in the Credential card, "
                "then test again."
            )
        return f"The probe of the system failed ({class_name or 'unknown error'})."
    if exc.status_code == 501:
        return _detail_message(detail) or "No connector matches this target's product."
    return _detail_message(detail) or "The probe failed."


async def _check_product(session: AsyncSession, operator: Operator, target: TargetORM) -> Step:
    try:
        fp = await probe_and_store_fingerprint(session, target, operator=operator)
    except (TargetSecretNotFoundError, TargetSecretForbiddenError) as secret_exc:
        return _secret_failure(secret_exc, operator)
    except HTTPException as exc:
        return Step(_TITLE_PRODUCT, "failed", _probe_http_failure(exc))
    if not fp.reachable:
        return Step(
            _TITLE_PRODUCT,
            "failed",
            "MEHO could not reach the system at this address.",
            "Check the host, the port and the network, then test again.",
        )
    version = f" {fp.version}" if fp.version else ""
    return Step(
        _TITLE_PRODUCT, "ok", f"Detected {fp.product}{version}. MEHO stored it on the target."
    )


async def check_credential_and_product(
    session: AsyncSession, operator: Operator, target: TargetORM
) -> list[Step]:
    """Run steps 1 and 2 in the caller's transaction; stop at the first failure."""
    credential = await _check_credential(session, operator, target)
    if credential.state != "ok":
        return [credential, _not_run(_TITLE_PRODUCT), _not_run(_TITLE_READ)]
    product = await _check_product(session, operator, target)
    if product.state != "ok":
        return [credential, product, _not_run(_TITLE_READ)]
    return [credential, product]


# ---------------------------------------------------------------------------
# Step 3: the first read
# ---------------------------------------------------------------------------


async def safe_reads_without_input(operator: Operator, connector_id: str) -> list[ReadChoice]:
    """Enabled ``safe`` reads of the connector that a call with no input accepts."""
    product, version, impl_id = parse_connector_id(connector_id)
    stmt = (
        select(EndpointDescriptor)
        .where(
            EndpointDescriptor.product == product,
            EndpointDescriptor.version == version,
            EndpointDescriptor.impl_id == impl_id,
            EndpointDescriptor.safety_level == "safe",
            EndpointDescriptor.requires_approval.is_(False),
            enabled_for_tenant_clause(tenant_id=operator.tenant_id),
            (EndpointDescriptor.tenant_id.is_(None))
            | (EndpointDescriptor.tenant_id == operator.tenant_id),
        )
        .order_by(EndpointDescriptor.op_id)
        .limit(_MAX_ROWS_SCANNED)
    )
    async with get_sessionmaker()() as db_session:
        rows = (await db_session.execute(stmt)).scalars().all()
    choices: list[ReadChoice] = []
    seen: set[str] = set()
    for row in rows:
        if row.op_id in seen:
            continue
        seen.add(row.op_id)
        if _empty_call_problems(row.op_id, row.parameter_schema, row.source_kind):
            continue
        choices.append(ReadChoice(op_id=row.op_id, summary=(row.summary or "").strip()))
        if len(choices) >= _MAX_CHOICES:
            break
    return choices


_ERROR_TEXTS: Final[dict[str, str]] = {
    "connector_auth_failed": (
        "The system refused the login. Check the credential in the Credential card."
    ),
    "connector_tls_verify_failed": (
        "MEHO could not trust the certificate of the system. Check the certificate settings "
        "of the target."
    ),
    "connector_timeout": "The system did not answer in time. Check the address and the network.",
    "connector_vault_forbidden": (
        "The secret store refused MEHO the read of the credential. Check the rights of the "
        "login MEHO uses for the secret store."
    ),
    "no_connector": "No connector matches this target's product and version.",
    "unknown_op": "The connector does not know this read. Check that its operations are on.",
    "awaiting_approval": "This read waits for a second person's approval, so it did not run.",
    "denied": "MEHO's policy refused this read.",
}


def _read_failure_text(envelope: dict[str, Any]) -> str:
    extras = envelope.get("extras") or {}
    code = str(extras.get("error_code") or envelope.get("status") or "error")
    if code == "target_secret_not_found":
        return str(envelope.get("error") or "MEHO found no secret for this target.")
    text = _ERROR_TEXTS.get(code)
    if text is not None:
        return text
    return f"The read failed (error code {code})."


async def pick_read(
    operator: Operator, target: TargetORM, op_id: str
) -> tuple[str | None, str | None, list[ReadChoice]]:
    """Return ``(connector_id, op_id to run, choices)`` for step 3.

    The connector names a test read: that read runs, whatever the form sent.
    Otherwise the form's ``op_id`` runs only when it is on the list of safe
    reads with no input that MEHO builds here, never because the form says so.
    """
    cls, label, _message = resolve_connector_or_label(target)
    connector_id = _build_connector_id(target).connector_id
    if cls is None or label is not None or connector_id is None:
        return None, None, []
    if cls.test_operation:
        return connector_id, cls.test_operation, []
    choices = await safe_reads_without_input(operator, connector_id)
    if op_id and any(choice.op_id == op_id for choice in choices):
        return connector_id, op_id, choices
    return connector_id, None, choices


async def run_test_read(
    operator: Operator, target: TargetORM, op_id_from_form: str, result: CheckResult
) -> Step:
    """Step 3: run the test read (or offer the picker); fill *result*."""
    connector_id, op_id, choices = await pick_read(operator, target, op_id_from_form.strip())
    if connector_id is None:
        return Step(
            _TITLE_READ,
            "failed",
            "No connector matches this target's product and version.",
            "Check the product of the target.",
        )
    if op_id is None:
        result.choices = choices
        if not choices:
            result.no_read = True
            return Step(
                _TITLE_READ,
                "not_run",
                "This connector has no read to test with. Steps 1 and 2 still count.",
            )
        return Step(_TITLE_READ, "not_run", _PICK_HINT)
    envelope = await call_operation(
        operator,
        {"connector_id": connector_id, "op_id": op_id, "target": target.name, "params": {}},
    )
    _log.info(
        "ui_target_test_read",
        target_id=str(target.id),
        tenant_id=str(operator.tenant_id),
        op_id=op_id,
        status=envelope.get("status"),
    )
    if envelope.get("status") == "ok":
        result.envelope = envelope
        return Step(_TITLE_READ, "ok", f"The read {op_id} worked on this target.")
    return Step(_TITLE_READ, "failed", _read_failure_text(envelope))
