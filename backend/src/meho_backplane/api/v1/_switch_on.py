# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""REST switch-ons that wait for an Admin's approval.

The REST routes that switch something on (``PATCH .../operations/{op}``
with ``is_enabled=true``, ``POST .../enable``, ``PUT .../tenant-settings/...``)
switch on at once only for a person in the web console. Any other caller
gets ``202`` with the answer shape of the operation PATCH
(:class:`~meho_backplane.api.v1.policy_classification.ClassificationRequestResponse`):
the switch-on waits for an Admin, and the answer names the approval request
(:mod:`meho_backplane.connectors.policy.switch_on`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any, Final

from fastapi import HTTPException
from fastapi import status as http_status
from fastapi.responses import JSONResponse

from meho_backplane.api.v1.policy_classification import ClassificationRequestResponse
from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.policy.switch_on import (
    SwitchOnChangedError,
    SwitchOnOtherTenantError,
    ask_switch_on,
    is_web_console_person,
    nothing_turns_on,
    switch_on_approver_sentence,
    switch_on_card,
)
from meho_backplane.operations.ingest import (
    BuiltinConnectorWriteForbiddenError,
    ConnectorNotFoundError,
    InvalidStateTransitionError,
    LegacyTenantConnectorCopyError,
)
from meho_backplane.operations.ingest.error_envelopes import (
    build_connector_legacy_tenant_copy_detail,
)
from meho_backplane.operations.tenant_operation_settings import (
    TenantOperationSettingNotFoundError,
    TenantOwnsConnectorError,
)

__all__ = ["SWITCH_ON_RESPONSES", "rest_switch_on", "switch_on_at_once", "switch_on_errors"]

#: The ``responses`` entry of a route that can switch something on.
SWITCH_ON_RESPONSES: Final[dict[int | str, dict[str, Any]]] = {
    http_status.HTTP_202_ACCEPTED: {
        "model": ClassificationRequestResponse,
        "description": (
            "The caller is not a person in the web console, so the switch-on waits until "
            "an Admin approves it (a platform admin for the whole install). Nothing is "
            "switched on yet."
        ),
    },
}

_STATUS_CODES: Final[dict[str, int]] = {"awaiting_approval": 202, "ok": 200, "denied": 403}


@contextmanager
def switch_on_errors() -> Iterator[None]:
    """Map the refusals of a switch-on check to the HTTP errors of the write routes."""
    try:
        yield
    except SwitchOnChangedError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SwitchOnOtherTenantError as exc:
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except BuiltinConnectorWriteForbiddenError as exc:
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=exc.detail) from exc
    except LegacyTenantConnectorCopyError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=build_connector_legacy_tenant_copy_detail(exc),
        ) from exc
    except TenantOwnsConnectorError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail={"detail": "tenant_owns_connector", "message": exc.message},
        ) from exc
    except TenantOperationSettingNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=exc.message) from exc
    except ConnectorNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidStateTransitionError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


async def switch_on_at_once[T](
    operator: Operator, params: dict[str, Any], write: Callable[[], Awaitable[T]]
) -> T:
    """Run the route's own *write* of a switch-on that does not wait.

    For a caller who is not a person in the web console the write runs
    only when it still turns nothing on, checked inside its transaction
    (``409`` when it would turn something on).
    """
    with switch_on_errors(), nothing_turns_on(operator, params):
        return await write()


async def rest_switch_on(
    operator: Operator, params: dict[str, Any], *, alone: bool = True
) -> JSONResponse | None:
    """Ask for the switch-on in *params*; ``None`` when the route writes at once.

    ``None`` for a person in the web console, and for a call that turns
    nothing on, also when a person switched it on while the request was
    made. *alone* is ``False`` when the call also sets other fields: from a
    caller who is not a person in the web console that is refused first
    (``400``), also when the operation is on, and nothing is saved.
    """
    if not alone and not is_web_console_person(operator):
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=(
                "switch_on_alone: switching on waits for an Admin's approval. Send "
                "is_enabled=true in a call of its own."
            ),
        )
    with switch_on_errors():
        card = await switch_on_card(operator, params)
    if card is None:
        return None
    result = await ask_switch_on(operator, params)
    status = str(result.get("status"))
    if status != "awaiting_approval":
        with switch_on_errors():
            if await switch_on_card(operator, params) is None:
                return None
    request_id = (result.get("extras") or {}).get("approval_request_id")
    message = (
        switch_on_approver_sentence(card, request_id)
        if status == "awaiting_approval"
        else str(result.get("error") or "The switch-on did not wait.")
    )
    body = ClassificationRequestResponse(
        status=status,
        approval_request_id=None if request_id is None else str(request_id),
        message=message,
        matched_operations=int(card["ops_switched_on"]),
        changed_operations=0,
    )
    return JSONResponse(
        status_code=_STATUS_CODES.get(status, 400), content=body.model_dump(mode="json")
    )
