# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Readiness probe for ``UI_SESSION_ENCRYPTION_KEY``.

Registered with :mod:`meho_backplane.health` from the FastAPI lifespan
(:mod:`meho_backplane.main`), beside the Keycloak / Vault / DB /
broadcast / docs probes.

Why this probe exists
---------------------
``UI_SESSION_ENCRYPTION_KEY`` is constructed lazily on the first
``GET /ui/auth/login`` request (see
:func:`~meho_backplane.ui.auth.session_store._get_fernet`). If a
deployment sets a malformed value — for example a 32-byte key encoded
with standard Base64 (``+`` and ``/``, as ``openssl rand -base64 32``
produces) instead of URL-safe Base64 (``-`` and ``_``) — the pod would
otherwise start and report ``/ready`` 200 while every browser login
crashes with HTTP 500.

Failing ``/ready`` when a set key cannot build a :class:`Fernet` keeps
Kubernetes from routing traffic to the broken pod and stops
``helm upgrade --wait`` before the rollout completes.

Optional UI installs
--------------------
An empty ``UI_SESSION_ENCRYPTION_KEY`` means the web console is not
configured on this install (API-only / headless mode). That state is
reported by :func:`~meho_backplane.features.build_features_block`
(``ui_surface.configured = False``, ``session_key = "missing"``) and
keeps this probe ``ok=True`` so API-only deploys stay ready.
"""

from __future__ import annotations

from meho_backplane.fernet_key import (
    FernetKeyState,
    fernet_key_problem,
    fernet_key_state,
)
from meho_backplane.health import ProbeResult
from meho_backplane.settings import get_settings

__all__ = [
    "PROBE_NAME",
    "FernetKeyState",
    "fernet_key_problem",
    "fernet_key_state",
    "ui_session_key_readiness_probe",
]

#: The ``name`` this probe registers under in ``/ready``.
PROBE_NAME = "ui_session_key"


def ui_session_key_readiness_probe() -> ProbeResult:
    """Check that a set ``UI_SESSION_ENCRYPTION_KEY`` builds a valid Fernet key.

    Synchronous and free of I/O: validates the key format locally so
    malformed values fail ``/ready`` with HTTP 503 before traffic cuts over.
    """
    key = get_settings().ui_session_encryption_key.get_secret_value()
    if not key:
        return ProbeResult(name=PROBE_NAME, ok=True, detail="not configured")
    problem = fernet_key_problem(key, env_var="UI_SESSION_ENCRYPTION_KEY")
    if problem is not None:
        return ProbeResult(name=PROBE_NAME, ok=False, detail=problem)
    return ProbeResult(name=PROBE_NAME, ok=True, detail="valid")
