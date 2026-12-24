# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shared pieces of the Azure operation tables.

Every family module of the Azure connector imports these:

* :class:`AzureTypedOp`: one operation, as the registrar passes it on.
* :data:`NO_PARAMS`: the parameter schema of an operation without parameters.
* :data:`TEXT_OR_NULL`: the JSON Schema type of a text field that may be null.

They live here and not in :mod:`meho_backplane.connectors.azure.typed_ops`,
because that module imports every family module. A family module that
imported it back would make an import cycle.
"""

from __future__ import annotations

from typing import Any, Final

from meho_backplane.connectors._shared.typed_ops import TypedOpSpec

__all__ = ["NO_PARAMS", "TEXT_OR_NULL", "AzureTypedOp"]


#: The row type of the operation tables of this connector.
AzureTypedOp = TypedOpSpec


#: The parameter schema of an operation that takes no parameters.
NO_PARAMS: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
    "examples": [{}],
}

#: The JSON Schema ``type`` of a text field that may be null.
TEXT_OR_NULL: Final[list[str]] = ["string", "null"]
