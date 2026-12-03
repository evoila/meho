# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The fresh sign-in the web console needs before it shows a secret value.

MEHO shows a secret value only on a page of the web console. The person
must have signed in again at most 5 minutes (300 seconds) before MEHO
shows the value. MEHO checks this when it shows the value, not when the
page opens. One fresh sign-in covers every value the person opens inside
the 5 minutes.

The sign-in that counts is the console's own second sign-in
(:mod:`meho_backplane.ui.auth.approval_sign_in_routes`): it forces a new
login (``prompt=login``, ``max_age=0``) with the console's approval client,
and the console keeps its token on the session row. The proof is that
token's ``auth_time``
(:func:`~meho_backplane.auth.fresh_sign_in.has_fresh_sign_in`). A missing
``auth_time`` fails.

Every console page that shows a value uses this one check: the value page
(:mod:`meho_backplane.ui.routes.secret_values.routes`), the Vault read and
a run with ``reveal_secret`` on the Operations page.
"""

from __future__ import annotations

import uuid
from typing import Final

from meho_backplane.auth.approval_sign_in import asked_for_credentials
from meho_backplane.auth.fresh_sign_in import has_fresh_sign_in
from meho_backplane.auth.operator import Operator
from meho_backplane.auth.web_approval_sign_in import is_web_approval_sign_in
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.approval_sign_in_routes import approval_sign_in_location
from meho_backplane.ui.auth.approval_token_store import approval_operator

__all__ = [
    "SECRET_VALUE_SIGN_IN_MAX_AGE_SECONDS",
    "has_fresh_secret_sign_in",
    "is_fresh_secret_sign_in",
    "secret_sign_in_link",
]

#: How old the console's second sign-in may be when MEHO shows a value.
SECRET_VALUE_SIGN_IN_MAX_AGE_SECONDS: Final[int] = 300


def is_fresh_secret_sign_in(
    session_operator: Operator, proof: Operator | None, *, now: float | None = None
) -> bool:
    """Whether *proof* lets the console show *session_operator* a secret value now.

    *proof* is the console's second sign-in of the session, or ``None``.
    It must be the same person, come from the console's approval client,
    have asked for credentials, and be at most
    :data:`SECRET_VALUE_SIGN_IN_MAX_AGE_SECONDS` old.
    """
    return (
        proof is not None
        and proof.sub == session_operator.sub
        and is_web_approval_sign_in(proof, get_settings())
        and asked_for_credentials(proof)
        and has_fresh_sign_in(proof, now=now, max_age_seconds=SECRET_VALUE_SIGN_IN_MAX_AGE_SECONDS)
    )


async def has_fresh_secret_sign_in(
    session_operator: Operator, session_id: uuid.UUID, *, now: float | None = None
) -> bool:
    """Whether the console session *session_id* may show a secret value now."""
    return is_fresh_secret_sign_in(session_operator, await approval_operator(session_id), now=now)


def secret_sign_in_link(return_to: str) -> str:
    """The link to the console's second sign-in, which comes back to *return_to*."""
    return approval_sign_in_location(return_to)
