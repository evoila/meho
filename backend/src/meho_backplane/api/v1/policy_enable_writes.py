# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The answer of the enable and operation PATCH routes when switching imported writes on waits.

With the ``CUSTOM_POLICY`` switch on, ``POST /{connector_id}/enable`` and
a PATCH with ``is_enabled=true`` ask for ``policy.enable_imported_writes``
(:mod:`meho_backplane.connectors.policy.enable_writes`) when they would
switch at least one imported write operation on. The route answers
``202`` with :class:`ClassificationRequestResponse` while the request
waits for an admin's click in the web console, and ``403`` when the
caller is not a person. Otherwise the route runs as before.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from fastapi import status as http_status
from fastapi.responses import JSONResponse

from meho_backplane.api.v1.policy_classification import ClassificationRequestResponse
from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.policy.enable_writes import (
    imported_writes_waiting,
    request_enable_writes,
)
from meho_backplane.connectors.policy.op_edit import PolicyEditAskRefused
from meho_backplane.operations.ingest import (
    BuiltinConnectorWriteForbiddenError,
    ConnectorNotFoundError,
    LegacyTenantConnectorCopyError,
    build_connector_legacy_tenant_copy_detail,
)

__all__ = ["ENABLE_RESPONSES", "ask_enable_writes"]

#: The extra answer of ``POST /{connector_id}/enable``.
ENABLE_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {
        "model": ClassificationRequestResponse,
        "description": (
            "With CUSTOM_POLICY on, the enable switches imported write operations on: it "
            "waits until an admin approves it in the web console."
        ),
    },
}

_STATUS_CODES = {"awaiting_approval": 202, "ok": 200, "denied": 403}


async def ask_enable_writes(
    operator: Operator, connector_id: str, op_id: str | None = None
) -> JSONResponse | None:
    """Ask for the enable when it waits; ``None`` when the route runs it at once.

    The scope is the caller's own tenant, as in the routes. Errors map to
    the same HTTP errors as the enable itself.
    """
    params: dict[str, Any] = {"connector_id": connector_id, "tenant_id": str(operator.tenant_id)}
    if op_id is not None:
        params["op_id"] = op_id
    try:
        if not await imported_writes_waiting(operator, connector_id, operator.tenant_id, op_id):
            return None
        result, message = await request_enable_writes(operator, params)
    except PolicyEditAskRefused as exc:
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except BuiltinConnectorWriteForbiddenError as exc:
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=exc.detail) from exc
    except LegacyTenantConnectorCopyError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=build_connector_legacy_tenant_copy_detail(exc),
        ) from exc
    except ConnectorNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    status = str(result.get("status"))
    extras = result.get("extras") or {}
    body = ClassificationRequestResponse(
        status=status,
        approval_request_id=extras.get("approval_request_id"),
        message=message,
        matched_operations=1,
        changed_operations=1 if status == "ok" else 0,
    )
    return JSONResponse(
        status_code=_STATUS_CODES.get(status, 400), content=body.model_dump(mode="json")
    )
