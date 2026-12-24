# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Remove secrets from the answer of an operation before anyone sees it.

The redaction policy of the connector runs first, then the view of the secret
fields: hidden by default, revealed only for a console value page.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from meho_backplane.auth.operator import Operator
from meho_backplane.broadcast.events import scrub_secret_named_values
from meho_backplane.connectors import OperationResult
from meho_backplane.no_store import mark_answer_holds_secret
from meho_backplane.operations._errors import result_connector_error
from meho_backplane.operations._secret_values import (
    fingerprint_hidden_values,
    hide_secret_values,
    reveal_hidden_values,
    without_caller_only_fields,
)
from meho_backplane.operations._vendor_text import redact_error_payload
from meho_backplane.operations.reveal_console_only import may_return_secret_values
from meho_backplane.redaction import RedactionMiddlewareResult, apply_connector_boundary_redaction

#: How an operation answers. ``"hidden"`` is the default view of every
#: operation: the secret-named fields without their values, and for a secret
#: read every value. ``"revealed"`` is a ``reveal_secret: true`` from a
#: console value page: the secret fields as the connector returned them.
#: An operation that makes a new credential always gets ``"hidden"``.
#: Only :func:`_secret_view` picks ``"revealed"``.
SecretView = Literal["hidden", "revealed"]


def _secret_view(
    operator: Operator,
    *,
    reveal_secret: bool,
    console_value_page: bool = False,
    op_class: str | None,
) -> SecretView:
    """The view of this call's answer: the one place that may pick ``"revealed"``.

    The values are put back only when the caller asked for them and
    :func:`~meho_backplane.operations.reveal_console_only.may_return_secret_values`
    says yes. An operation that makes a new credential stores it and answers
    with the place: its answer is never revealed.
    """
    if (
        reveal_secret
        and op_class != "credential_mint"
        and may_return_secret_values(operator, console_value_page=console_value_page)
    ):
        return "revealed"
    return "hidden"


async def _protect_secret_values(
    redaction: RedactionMiddlewareResult,
    *,
    op_id: str,
    secret_view: SecretView,
    error_cleanup: bool = False,
) -> RedactionMiddlewareResult:
    """Build what the caller sees and what the audit row stores.

    ``redacted`` becomes the caller's answer. Every operation returns the
    default view (:func:`hide_secret_values`: the secret-named fields hidden,
    every value of a secret read hidden) unless *secret_view* is
    ``"revealed"`` (:func:`_secret_view`); then the fields the default view hides
    are put back as the connector returned them (:func:`reveal_hidden_values`),
    and the redaction of the other fields stays. An operation that makes a
    new credential gets the same view: it stores the credential in Vault and
    answers with the place, and a secret field in its answer is hidden like
    in any other answer. A revealed answer is
    marked (:func:`~meho_backplane.no_store.mark_answer_holds_secret`), so
    the HTTP answer that carries it says ``Cache-Control: no-store``.

    The default view runs in a worker thread, like the redaction pass of a
    script: a large text value in the answer takes time to read, and the
    event loop keeps serving other requests meanwhile.

    ``raw`` -- the copy the audit row stores as ``raw_payload`` -- gets a
    keyed fingerprint in place of every value the default view hides, whether
    the caller saw the value or not. So no secret value is stored in the
    audit table. A caller-only field of the operation
    (:func:`without_caller_only_fields`) is stored as one fixed mark: the
    caller gets it, the audit row does not.

    With *error_cleanup*, a multi-step error envelope, the full error cleanup
    (:func:`redact_error_payload`: the secret-field walk, then the pinned
    Tier-1 default policy) runs over the answer and the default view first.
    So a value that only the cleanup hides, for example a bearer token under
    a shadow-mode policy, is fingerprinted as well. Raises when the cleanup
    fails; the caller then withholds the envelope.
    """
    redacted = redaction.redacted
    shown = await asyncio.to_thread(hide_secret_values, op_id, redacted, raw=redaction.raw)
    if error_cleanup:
        redacted, shown = redact_error_payload(redacted), redact_error_payload(shown)
    if secret_view == "revealed":
        caller = reveal_hidden_values(redaction.raw, redacted, shown)
        # The answer carries the values: no browser or proxy may keep it.
        mark_answer_holds_secret()
    else:
        caller = shown
    stored = without_caller_only_fields(op_id, fingerprint_hidden_values(redaction.raw, shown))
    return redaction.model_copy(update={"raw": stored, "redacted": caller})


def _apply_redaction_middleware(
    *,
    raw: Any,
    connector_id: str,
    operator: Operator,
    op_id: str,
    op_class: str,
) -> RedactionMiddlewareResult | OperationResult:
    """Wrap :func:`apply_connector_boundary_redaction` with error capture.

    The middleware is pure-Python regex over a Pydantic-validated
    policy; it can fail only on (a) the lazy default-policy YAML
    load (e.g. a packaging accident drops ``default.yaml``) or
    (b) an unforeseen Python-level exception inside the engine.
    The dispatcher must convert either to a structured
    ``connector_error`` :class:`OperationResult` rather than letting
    the exception bubble -- the never-raises contract is the only
    reason "store raw → redact → reduce" is safe at runtime. If we
    raised instead, the caller would see a 500 with **no audit
    record of the raw response**, defeating the trust-boundary
    discipline this middleware exists to enforce.

    The ``tenant`` label passes through as the operator's tenant id
    in string form (the resolver compares against the policy
    schema's ``Annotated[str | None]`` field). ``None`` tenant id
    (the chassis-era audit shape) flows through as ``None`` so the
    resolver only matches a non-tenant-scoped override.

    For a ``credential_mint`` op (an op whose answer holds a new
    credential, such as a Vault SecretID or a Harbor robot secret) the
    ``raw`` copy that goes to the audit row gets the secret-named values
    replaced (:func:`scrub_secret_named_values`). What the caller sees is
    built later, by the default view (:func:`_protect_secret_values`).
    """
    tenant = str(operator.tenant_id) if operator.tenant_id is not None else None
    try:
        redaction = apply_connector_boundary_redaction(
            raw,
            connector_id=connector_id,
            tenant=tenant,
            op=op_id,
        )
    except Exception as exc:
        return result_connector_error(op_id, exc, 0.0)
    if op_class != "credential_mint":
        return redaction
    # The audit row's raw copy of an op that makes a new credential keeps
    # only the other fields.
    audit_raw, _ = scrub_secret_named_values(redaction.raw)
    return redaction.model_copy(update={"raw": audit_raw})
