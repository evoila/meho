# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Leaf validation helpers for Fernet key settings.

Zero internal ``meho_backplane`` imports so both :mod:`meho_backplane.features`
(imported by :mod:`meho_backplane.health`) and readiness probes can share one
validator without introducing an import cycle.

Secret safety
-------------
Neither the key nor any substring of it ever appears in returned strings.
"""

from __future__ import annotations

from typing import Literal

from cryptography.fernet import Fernet

__all__ = [
    "FernetKeyState",
    "fernet_key_problem",
    "fernet_key_state",
]

FernetKeyState = Literal["configured", "missing", "malformed"]


def fernet_key_problem(key: str, *, env_var: str = "UI_SESSION_ENCRYPTION_KEY") -> str | None:
    """Return a plain-English problem string when *key* is not a valid Fernet key.

    Returns ``None`` when *key* is empty (unset) or constructs a valid
    :class:`Fernet`. Never echoes *key* or any slice of it.
    """
    if not key:
        return None
    try:
        Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        if "+" in key or "/" in key:
            return (
                f"{env_var} uses standard base64 ('+' or '/'); "
                "Fernet requires 32 url-safe base64 bytes ('-' and '_'). "
                "Replace '+' with '-' and '/' with '_', or generate a new key "
                "with Fernet.generate_key()."
            )
        return (
            f"{env_var} is not a valid 32-byte url-safe base64 Fernet key. "
            "Generate a key with Fernet.generate_key()."
        )
    return None


def fernet_key_state(key: str) -> FernetKeyState:
    """Classify a Fernet key setting as ``missing``, ``malformed``, or ``configured``."""
    if not key:
        return "missing"
    if fernet_key_problem(key) is not None:
        return "malformed"
    return "configured"
