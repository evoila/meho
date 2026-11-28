# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The one rule for a DNS name that MEHO puts on a ``dig`` command line.

A name holds only letters, digits, ``-``, ``_``, ``.`` and ``*``, and does
not start with ``-``. So ``dig`` always reads it as the name to look up,
never as a server (``@...``) or an option (``-...``). A trailing ``.`` is
allowed. The same rule is the ``pattern`` of each schema property (the
dispatcher refuses the call with ``invalid_params``) and is checked again
by the handlers, so a direct call is refused before a command is built.
"""

from __future__ import annotations

import re
from typing import Any

__all__ = ["DNS_NAME_PATTERN", "dns_name_property", "ensure_dns_name"]

#: JSON Schema ``pattern`` of a DNS name. The handlers match it with
#: :func:`re.fullmatch`, so a trailing newline is refused there too.
DNS_NAME_PATTERN: str = r"^[A-Za-z0-9_.*][A-Za-z0-9_.*-]*$"

_DNS_NAME_RE = re.compile(DNS_NAME_PATTERN.removeprefix("^").removesuffix("$"))


def dns_name_property(description: str) -> dict[str, Any]:
    """Return the schema property of a DNS name, with its own description."""
    return {
        "type": "string",
        "minLength": 1,
        "pattern": DNS_NAME_PATTERN,
        "description": (
            f"{description} Letters, digits, '-', '_', '.' and '*' only; must not start with '-'."
        ),
    }


def ensure_dns_name(value: str, *, field: str) -> str:
    """Return *value* when it is a DNS name by the rule, else raise ``ValueError``."""
    if not isinstance(value, str) or _DNS_NAME_RE.fullmatch(value) is None:
        raise ValueError(
            f"{field} must be a DNS name: letters, digits, '-', '_', '.' and '*' only, "
            "and it must not start with '-'"
        )
    return value
