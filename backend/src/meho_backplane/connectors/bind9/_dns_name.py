# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The one rule for a DNS name that MEHO puts on a ``dig`` command line.

A name holds only letters, digits, ``-``, ``_``, ``.`` and ``*``, and does
not start with ``-``. So ``dig`` always reads it as the name to look up,
never as a server (``@...``) or an option (``-...``). Every ``dig`` command
puts the name right after ``-q``, so a one-label name such as ``IN`` or
``A`` is read as the name, not as a class or a type. A trailing ``.`` is
allowed. A reverse name with a ``/`` (``0/26.2.0.192.in-addr.arpa``) and a
name in Unicode form are refused; write an IDN in its ``xn--`` form. The
same rule is the ``pattern`` of each schema property (the
dispatcher refuses the call with ``invalid_params``) and is checked again
by the handlers, so a direct call is refused before a command is built.
"""

from __future__ import annotations

import re
from typing import Any

from meho_backplane.connectors.base import ConnectorInvalidParamsError

__all__ = ["DNS_NAME_PATTERN", "dns_name_property", "ensure_dns_name"]

_DNS_NAME_BODY: str = r"[A-Za-z0-9_.*][A-Za-z0-9_.*-]*"

#: JSON Schema ``pattern`` of a DNS name. ``(?!\n)`` after ``$`` makes the
#: match end at the true end of the value: Python's ``re.search`` (which the
#: dispatcher's schema check uses) also lets ``$`` match before a final
#: newline. The handlers match the same rule with :func:`re.fullmatch`.
DNS_NAME_PATTERN: str = rf"^{_DNS_NAME_BODY}$(?!\n)"

_DNS_NAME_RE = re.compile(_DNS_NAME_BODY)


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
    """Return *value* when it is a DNS name by the rule, else refuse the input."""
    if not isinstance(value, str) or _DNS_NAME_RE.fullmatch(value) is None:
        raise ConnectorInvalidParamsError(
            f"{field} must be a DNS name: letters, digits, '-', '_', '.' and '*' only, "
            "and it must not start with '-'",
            path=f"$.{field}",
        )
    return value
