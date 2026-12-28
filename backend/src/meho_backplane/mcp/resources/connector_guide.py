# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``meho://connectors/{connector_id}/guide`` — the how-to guides of a connector.

The same guides as ``agent_guide`` in ``list_operation_groups``
(:mod:`meho_backplane.operations._connector_guides`), with every text whole.

Checks, in this order:

* a tool profile without ``list_operation_groups`` never reaches this module
  (``profile_tools``), and one with a connector list is refused for a
  connector outside it, as the tool is;
* an unknown connector, another tenant's connector among them, and one with
  no operations loaded yet are refused with the error of the tool;
* a guide file that cannot be read fails the read. It is not "no guide".

A known connector with no fitting guide gives an empty ``guides`` list.

The guides ship with MEHO or with an installed connector package, whose
folder passed the start-up check, so they are not marked as untrusted text.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

import structlog

from meho_backplane import answer_limits
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.guides import GuideError
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.mcp.profiles import profile_admits_connector
from meho_backplane.mcp.registry import ResourceTemplateDefinition, register_mcp_resource
from meho_backplane.mcp.server import (
    McpInternalError,
    McpInvalidParamsError,
    McpPermissionDeniedError,
)
from meho_backplane.operations._code_presence import connector_code_missing
from meho_backplane.operations._connector_guides import (
    GUIDE_ERROR_TEXT,
    fit_guides,
    guides_for_connector,
)
from meho_backplane.operations._lookup import parse_connector_id
from meho_backplane.operations.meta_tools import (
    ConnectorNotIngestedError,
    UnknownConnectorError,
    _require_dispatchable_connector,
)

_log = structlog.get_logger(__name__)


async def _connector_guide_handler(operator: Operator, bound: dict[str, str]) -> dict[str, Any]:
    """Return the guides that fit the connector for the caller."""
    connector_id = unquote(bound["connector_id"])
    if not profile_admits_connector(operator.mcp_tool_profile, connector_id):
        raise McpPermissionDeniedError(
            f"forbidden: connector {connector_id[:128]!r} is not in your "
            f"{operator.mcp_tool_profile!r} profile.",
            data={"reason": "connector_not_in_profile", "profile": operator.mcp_tool_profile},
        )
    product, version, impl_id = parse_connector_id(connector_id)
    triple = {"product": product, "version": version, "impl_id": impl_id}
    try:
        await _require_dispatchable_connector(
            operator=operator, connector_id=connector_id, **triple
        )
    except (UnknownConnectorError, ConnectorNotIngestedError) as exc:
        raise McpInvalidParamsError(str(exc), data=exc.as_error_data()) from exc
    async with get_sessionmaker()() as session:
        code_missing = await connector_code_missing(session, tenant_id=operator.tenant_id, **triple)
    try:
        guides = [] if code_missing else await guides_for_connector(operator, **triple)
    except GuideError as exc:
        _log.error("connector_guides_unreadable", source=exc.source, reason=exc.reason)
        raise McpInternalError(GUIDE_ERROR_TEXT, data={"reason": "guides_unreadable"}) from exc
    return fit_guides(
        {"connector_id": connector_id}, guides, answer_limits.COMPLETE_ANSWER_WIRE_BYTES
    )


register_mcp_resource(
    definition=ResourceTemplateDefinition(
        uriTemplate="meho://connectors/{connector_id}/guide",
        name="Connector guide",
        description=(
            "The how-to guides that ship with a connector, for the versions your "
            "tenant runs: which operations to call in which order, how names and "
            "IDs look, and how to preview and make a change. `connector_id` is the "
            "one `list_operation_groups` takes, e.g. `k8s-1.x`. That tool shows the "
            "same guides in `agent_guide`; read this resource when a `body` there is "
            "null. An empty `guides` list means no guide fits. An unknown connector "
            "is an error."
        ),
        required_role=TenantRole.OPERATOR,
        profile_tools=("list_operation_groups",),
    ),
    handler=_connector_guide_handler,
)
