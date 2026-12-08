# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Proof that a person is present when they approve.

An approve is a person's decision (v0.1-spec §7). On every surface the
person's sign-in must be recent and must have asked for their
credentials. On the command line and REST the token must come from the
person's own approval sign-in (#5515):

* the token's ``azp`` claim is the approval client
  (:attr:`~meho_backplane.settings.Settings.keycloak_cli_approve_client_id`,
  default ``meho-cli-approve``), and the principal is a person. A stored
  ``meho login`` token, an MCP token or any other token gets the same
  ``401`` as an old sign-in, whatever its ``auth_time``;
* the sign-in is young enough for the request: the token's ``auth_time``
  is at most ``FRESH_SIGN_IN_MAX_AGE_SECONDS`` old (the approval window,
  default 15 minutes), or for a request whose operation is ``destructive``
  at most ``PER_ACTION_SIGN_IN_MAX_AGE_SECONDS`` old (default five
  minutes). Each risk level has its own limit; the window does not cap
  the destructive limit, and the destructive limit does not cap the
  window. A token without ``auth_time`` never approves;
* the sign-in asked for the person's credentials: the token's ``acr`` is
  set and is not ``"0"``. With no level-of-authentication mapping,
  Keycloak gives ``"1"`` to a sign-in that asked for the password and
  ``"0"`` to one that did not. The approval client's own sign-in flow
  always asks, so its tokens carry ``"1"`` (or a higher level).

In the web interface the console session's own token is the proof
(:func:`check_fresh_web_approval_sign_in`). The browser never holds that
token: the console got it from the console login (the ``meho-web``
client), so there is no client check. The age and ``acr`` checks are the
same as on REST. When the sign-in is too old, the console sends the
person to a new login with ``prompt=login`` and ``max_age=0``, which asks
for the credentials also in a remembered browser.

Inside the window one sign-in may approve several requests. A request
whose operation is ``destructive`` is stricter: its sign-in must not have
approved anything else, and must not have removed the person's own block.
The age check and that rule need the request (its risk level) and the
audit log, so they live in
:func:`~meho_backplane.operations.approval_queue.approve_request`.
:func:`check_fresh_approval_sign_in` and
:func:`check_fresh_web_approval_sign_in` run before the request is read;
they refuse a sign-in that is too old for both limits.

The approval level (#6281). With no level mapping in the realm, every
sign-in that asked for credentials carries ``acr`` ``"1"``, whatever flow
ran. So the realm maps levels to names (``acr.loa.map``): level 2
``meho-approve`` is given only by the approval sign-in flow, level 3
``meho-touch`` only by the passkey touch. A higher level counts where a
lower one is asked for (:data:`APPROVAL_LEVEL_ACRS`). The setting
:attr:`~meho_backplane.settings.Settings.approval_sign_in_level` says what
MEHO does with a token of the approval client that lacks the level:
``off`` accepts it as before, ``observe`` accepts it, logs
``approval_sign_in_level_missing`` and marks the audit row, ``required``
refuses it with the same ``401`` and one more sentence that names
``approvals.sign_in`` in ``/api/v1/health``. ``auto`` (the default) is
``observe`` only while MEHO's check of the approval sign-in shows for sure
that the realm does not give the level, else ``required`` (also when the
check failed); the routes resolve it with
:func:`~meho_backplane.auth.approval_sign_in_flow.sign_in_level_in_force`.

The console's approval sign-in (#6282). The console has its own approval
client
(:attr:`~meho_backplane.settings.Settings.ui_keycloak_approve_client_id`,
default ``meho-web-approve``), bound to the same approval sign-in flow.
The console's normal login does not use it. When the level is required,
the console sends the person to a sign-in with this client and keeps the
token of that sign-in on the session row. An approve then needs that
token
(:func:`~meho_backplane.auth.web_approval_sign_in.check_web_approval_sign_in`):
the same person as the session, the console's approval client, credentials asked, recent, and
the approval level. A normal console session, also a fresh one, never
carries the level. With ``observe`` or ``off`` the console approves as
before on the session's own sign-in; ``observe`` records the level it saw.

A refreshed token keeps the time of the first sign-in (RFC 9470 §6.1), so
renewing a token never makes the window longer. The refusal is ``401``
with the RFC 9470 §3 challenge, so the command line knows to open a new
browser sign-in. A token whose ``acr`` is one of
:attr:`~meho_backplane.settings.Settings.approval_one_time_code_acr_values`
is recorded as a one-time code step; it needs the same checks.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

import structlog
from fastapi import HTTPException

from meho_backplane.auth.fresh_sign_in import fresh_sign_in_challenge, has_fresh_sign_in
from meho_backplane.auth.operator import Operator, is_human_principal
from meho_backplane.settings import Settings, get_settings

__all__ = [
    "APPROVAL_LEVEL_ACR",
    "APPROVAL_LEVEL_ACRS",
    "FRESH_SIGN_IN_REMEDIATION",
    "LEVEL_MISSING_REMEDIATION",
    "LEVEL_UNCHECKED_REMEDIATION",
    "TOUCH_AMR",
    "TOUCH_LEVEL_ACR",
    "WEB_FRESH_SIGN_IN_REMEDIATION",
    "WEB_LEVEL_MISSING_REMEDIATION",
    "ApprovalAuth",
    "TouchBinding",
    "TouchPresence",
    "approval_sign_in_max_age",
    "asked_for_credentials",
    "check_fresh_approval_sign_in",
    "check_fresh_web_approval_sign_in",
    "fresh_sign_in_required",
    "has_approval_level",
    "has_fresh_web_approval_sign_in",
    "is_approval_sign_in",
    "test_mode_robot_auth",
]

ApprovalChannel = Literal["rest", "web"]
ApprovalMethod = Literal["fresh_sign_in", "one_time_code", "test_mode_robot_session"]

#: The ``acr`` Keycloak gives a sign-in that did not ask for credentials.
_NO_CREDENTIAL_ACR: Final[str] = "0"

#: The ``acr`` the approval sign-in flow gives (level 2 in the realm's ``acr.loa.map``).
APPROVAL_LEVEL_ACR: Final[str] = "meho-approve"

#: The ``acr`` values that carry the approval level: the approval sign-in
#: (level 2) and the higher passkey touch (level 3). Level 1 is any normal
#: sign-in and has no name.
APPROVAL_LEVEL_ACRS: Final[frozenset[str]] = frozenset({APPROVAL_LEVEL_ACR, "meho-touch"})

#: The ``acr`` the passkey touch flow gives (level 3 in the realm's ``acr.loa.map``).
TOUCH_LEVEL_ACR: Final[str] = "meho-touch"

#: The value the passkey step of the touch flow adds to ``amr``.
TOUCH_AMR: Final[str] = "hwk"

#: The text a refused approve carries after its machine-readable prefix.
FRESH_SIGN_IN_REMEDIATION: Final[str] = (
    "sign in again: an approve needs a fresh approval sign-in. "
    "`meho approvals approve <id>` opens the browser sign-in for you. "
    "A stored `meho login` token, an MCP token or an API token never approves."
)

#: The sentence a refused approve adds when the only missing part is the approval level.
LEVEL_MISSING_REMEDIATION: Final[str] = (
    "Your sign-in did not reach the approval level. "
    "An admin must check approvals.sign_in in /api/v1/health."
)

#: The same sentence for a console approve: it names the console's approval client (#6282).
WEB_LEVEL_MISSING_REMEDIATION: Final[str] = (
    "Your sign-in did not reach the approval level. "
    "An admin must check approvals.web_sign_in in /api/v1/health."
)

#: The sentence instead, when the level is required because MEHO's check of the realm failed.
LEVEL_UNCHECKED_REMEDIATION: Final[str] = (
    "MEHO could not check the approval sign-in of the realm. Try again in a moment."
)

#: The text the web interface shows when the console sign-in is too old.
WEB_FRESH_SIGN_IN_REMEDIATION: Final[str] = (
    "Sign in again to approve. An approval needs a recent sign-in with your "
    "password or a passkey, and a destructive operation needs a sign-in of its own."
)


@dataclass(frozen=True)
class TouchPresence:
    """What Keycloak said about one passkey touch (from the touch's ID token).

    ``acr`` is the sign-in level, ``amr`` the list of methods, ``auth_time``
    when the person touched the passkey.
    """

    acr: str
    amr: tuple[str, ...]
    auth_time: int

    def audit_payload(self) -> dict[str, Any]:
        """The ``presence`` block of the audit row."""
        return {"acr": self.acr, "amr": list(self.amr), "auth_time": self.auth_time}


@dataclass(frozen=True)
class TouchBinding:
    """Which requests one passkey touch approves.

    ``hash`` is the binding hash of the touch challenge, made with
    ``algorithm``. It names ``request_ids`` exactly as they were when the
    person started the touch, and ``card_hash`` names the approval card the
    person saw. ``challenge_id`` is the id of the challenge row
    (:mod:`meho_backplane.operations.approval_presence`).
    """

    algorithm: str
    hash: str
    request_ids: tuple[str, ...]
    card_hash: str
    challenge_id: str

    def audit_payload(self) -> dict[str, Any]:
        """The ``binding`` block of the audit row."""
        return {
            "algorithm": self.algorithm,
            "hash": self.hash,
            "request_ids": list(self.request_ids),
            "card_hash": self.card_hash,
            "challenge_id": self.challenge_id,
        }


@dataclass(frozen=True)
class ApprovalAuth:
    """How a person proved they were present for one approve.

    ``channel`` is where the approve came from, ``method`` how the person
    proved presence, ``auth_time`` the sign-in time from the token, ``acr``
    how the person signed in (the token's ``acr`` claim, or ``None``).
    ``sid`` is the Keycloak session id; it is never written to the audit
    row as is, only as part of :meth:`sign_in_key`.

    ``presence`` and ``binding`` are set only when the person also touched a
    passkey for this approve: what Keycloak said about the touch, and which
    requests the touch names. Both are ``None`` otherwise.

    ``presence_observe`` is set only when ``APPROVAL_PRESENCE_TOUCH`` is
    ``observe`` and the console ran a passkey touch next to the sign-in
    check (#6215): ``{"result": "ok" or the reason the touch failed,
    "challenge_id": the id of the challenge row}``. It only records; the
    sign-in check decided.

    ``level_missing`` is ``True`` when ``APPROVAL_SIGN_IN_LEVEL`` is
    ``observe`` and the token lacked the approval level (#6281); the audit
    row then says so next to the ``acr`` it saw. ``level_in_force`` is what
    MEHO did with the level for this approve (``off``, ``observe`` or
    ``required``); the audit row records it too.

    ``test_mode_robot`` is ``True`` when the robot login of test mode
    (``YOLO_MODE``) approved in the web console without the approval
    sign-in (:func:`test_mode_robot_auth`). The proof is then the
    session's own sign-in, and the audit row says so.
    """

    channel: ApprovalChannel
    method: ApprovalMethod
    auth_time: int
    sid: str | None = None
    acr: str | None = None
    presence: TouchPresence | None = None
    binding: TouchBinding | None = None
    presence_observe: Mapping[str, str] | None = None
    level_missing: bool = False
    level_in_force: str | None = None
    test_mode_robot: bool = False

    def sign_in_key(self, sub: str) -> str:
        """A short hash that names one sign-in of *sub*.

        Built from ``sub``, ``sid`` and ``auth_time``. The audit row keeps
        the hash, not the session id. The ``destructive`` rule uses it to
        find what else this sign-in approved.
        """
        raw = f"{sub}\n{self.sid or ''}\n{self.auth_time}"
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    def audit_payload(self, sub: str, *, single_use: bool = False) -> dict[str, Any]:
        """The ``approval_auth`` block of the ``approval.decision`` audit row.

        *single_use* marks an approve that used the sign-in alone (a
        ``destructive`` request): the sign-in approves nothing more.
        """
        payload: dict[str, Any] = {
            "channel": self.channel,
            "method": self.method,
            "auth_time": self.auth_time,
            "acr": self.acr,
            "sign_in_key": self.sign_in_key(sub),
        }
        if single_use:
            payload["single_use"] = True
        if self.level_missing:
            payload["level_missing"] = True
        if self.level_in_force is not None:
            payload["level_in_force"] = self.level_in_force
        if self.test_mode_robot:
            payload["test_mode_robot"] = True
        if self.presence is not None:
            payload["presence"] = self.presence.audit_payload()
        if self.binding is not None:
            payload["binding"] = self.binding.audit_payload()
        if self.presence_observe is not None:
            payload["presence_observe"] = dict(self.presence_observe)
        return payload


def fresh_sign_in_required(
    *,
    reason: str,
    max_age_seconds: int | None = None,
    extra: str | None = None,
    remediation: str = FRESH_SIGN_IN_REMEDIATION,
) -> HTTPException:
    """Build the ``401`` that asks for a fresh sign-in (RFC 9470 §3).

    The shared :func:`~meho_backplane.auth.fresh_sign_in.fresh_sign_in_challenge`
    builds it. *reason* is the machine-readable prefix of ``detail``.
    *max_age_seconds* is the ``max_age`` of the challenge; it defaults to
    the approval window (``FRESH_SIGN_IN_MAX_AGE_SECONDS``). *extra* is
    one more sentence at the end of ``detail``. *remediation* is the text
    after the prefix; it names the command that opens the sign-in.
    """
    if max_age_seconds is None:
        max_age_seconds = get_settings().fresh_sign_in_max_age_seconds
    detail = f"{reason}: {remediation}"
    if extra:
        detail = f"{detail} {extra}"
    return fresh_sign_in_challenge(detail, max_age_seconds=max_age_seconds)


def is_approval_sign_in(operator: Operator, settings: Settings) -> bool:
    """Whether the token comes from a person's approval sign-in (#5515).

    True only for a person whose token's ``azp`` claim is the approval
    client. An empty client setting means no token is one.
    """
    client_id = settings.keycloak_cli_approve_client_id
    return bool(client_id) and is_human_principal(operator) and operator.azp == client_id


def asked_for_credentials(operator: Operator) -> bool:
    """Whether the token's ``acr`` shows a sign-in that asked for credentials.

    False for a token without ``acr`` and for ``acr`` ``"0"``.
    """
    return operator.acr is not None and operator.acr != _NO_CREDENTIAL_ACR


def has_approval_level(operator: Operator) -> bool:
    """Whether the token's ``acr`` is the approval level or a higher one (#6281)."""
    return operator.acr in APPROVAL_LEVEL_ACRS


def approval_sign_in_max_age(settings: Settings, *, destructive: bool) -> int:
    """How old a sign-in may be, in seconds, to approve a request of this risk level.

    The approval window (``FRESH_SIGN_IN_MAX_AGE_SECONDS``) for every
    request but one whose operation is ``destructive``; that one has its
    own limit, ``PER_ACTION_SIGN_IN_MAX_AGE_SECONDS``.
    """
    if destructive:
        return settings.per_action_sign_in_max_age_seconds
    return settings.fresh_sign_in_max_age_seconds


def _longest_sign_in_max_age(settings: Settings) -> int:
    """The longer of the two limits of :func:`approval_sign_in_max_age`."""
    return max(
        approval_sign_in_max_age(settings, destructive=False),
        approval_sign_in_max_age(settings, destructive=True),
    )


def _approval_auth(
    operator: Operator,
    settings: Settings,
    *,
    channel: ApprovalChannel,
    auth_time: int,
    level_missing: bool = False,
    level_in_force: str | None = None,
) -> ApprovalAuth:
    """The proof for a sign-in that passed the checks."""
    one_time_code = operator.acr is not None and (
        operator.acr in settings.approval_one_time_code_acr_values
    )
    return ApprovalAuth(
        channel=channel,
        method="one_time_code" if one_time_code else "fresh_sign_in",
        auth_time=auth_time,
        sid=operator.sid,
        acr=operator.acr,
        level_missing=level_missing,
        level_in_force=level_in_force,
    )


def test_mode_robot_auth(operator: Operator) -> ApprovalAuth:
    """The proof for a console decision by the robot login of test mode.

    The session's own sign-in, not a fresh one: the method is
    ``test_mode_robot_session`` and the proof is marked ``test_mode_robot``. The caller
    checks first that test mode is on and that *operator* is its robot
    login (:func:`~meho_backplane.yolo_mode.is_test_mode_robot`).
    """
    return ApprovalAuth(
        channel="web",
        method="test_mode_robot_session",
        auth_time=operator.auth_time or 0,
        sid=operator.sid,
        acr=operator.acr,
        test_mode_robot=True,
    )


def check_fresh_approval_sign_in(
    operator: Operator,
    settings: Settings,
    *,
    now: float | None = None,
    level_in_force: str | None = None,
    level_check_failed: bool = False,
    remediation: str = FRESH_SIGN_IN_REMEDIATION,
) -> ApprovalAuth:
    """Return the proof for a token approve, or raise the ``401`` challenge.

    The token must come from the person's approval sign-in
    (:func:`is_approval_sign_in`), that sign-in must have asked for
    credentials (:func:`asked_for_credentials`), and it must be young
    enough for some request: ``auth_time`` at most the longer of the two
    limits of :func:`approval_sign_in_max_age` old
    (:func:`~meho_backplane.auth.fresh_sign_in.has_fresh_sign_in`). When
    the approval level is required the token must also carry it
    (:func:`has_approval_level`). *level_in_force* is ``off``, ``observe``
    or ``required``, as the route resolved ``APPROVAL_SIGN_IN_LEVEL``
    (:func:`~meho_backplane.auth.approval_sign_in_flow.sign_in_level_in_force`);
    without it the setting is used, and an unresolved ``auto`` counts as
    ``required`` (fail closed). This
    runs before the request is read; the limit of the request's own risk
    level is applied in
    :func:`~meho_backplane.operations.approval_queue.approve_request`. A
    token with no ``auth_time`` or no ``acr`` is refused (fail closed).
    Every refusal is the same ``401``. Only when the approval level is the
    one missing part, the detail adds :data:`LEVEL_MISSING_REMEDIATION`,
    or :data:`LEVEL_UNCHECKED_REMEDIATION` when *level_check_failed* says
    the level is required only because MEHO's check of the realm failed.
    *remediation* is the text of the ``401`` after its prefix; the unblock
    of a person's own login names its own command there.
    """
    mode = level_in_force or settings.approval_sign_in_level
    if mode not in ("off", "observe"):
        mode = "required"
    approval_client = is_approval_sign_in(operator, settings)
    credentials = asked_for_credentials(operator)
    level = has_approval_level(operator)
    level_refused = mode == "required" and not level
    auth_time = operator.auth_time
    other_checks_pass = (
        auth_time is not None
        and approval_client
        and credentials
        and has_fresh_sign_in(operator, now=now, max_age_seconds=_longest_sign_in_max_age(settings))
    )
    if auth_time is None or not other_checks_pass or level_refused:
        structlog.get_logger(__name__).warning(
            "approval_sign_in_not_fresh",
            operator_sub=operator.sub,
            has_auth_time=operator.auth_time is not None,
            approval_client=approval_client,
            asked_for_credentials=credentials,
            approval_level=level,
        )
        raise fresh_sign_in_required(
            reason="fresh_sign_in_required",
            max_age_seconds=settings.fresh_sign_in_max_age_seconds,
            extra=_level_remedy(level_check_failed) if other_checks_pass else None,
            remediation=remediation,
        )
    level_missing = mode == "observe" and not level
    if level_missing:
        structlog.get_logger(__name__).warning(
            "approval_sign_in_level_missing", operator_sub=operator.sub, acr=operator.acr
        )
    return _approval_auth(
        operator,
        settings,
        channel="rest",
        auth_time=auth_time,
        level_missing=level_missing,
        level_in_force=mode,
    )


def _level_remedy(check_failed: bool) -> str:
    """The sentence a refused approve adds when the approval level is the one missing part."""
    return LEVEL_UNCHECKED_REMEDIATION if check_failed else LEVEL_MISSING_REMEDIATION


def has_fresh_web_approval_sign_in(
    operator: Operator, settings: Settings, *, now: float | None = None
) -> bool:
    """Whether the console session's sign-in may still approve some request.

    True when the person's sign-in asked for credentials
    (:func:`asked_for_credentials`) and is at most the longer of the two
    limits of :func:`approval_sign_in_max_age` old. The console uses it to
    offer a new sign-in instead of the Approve button.
    """
    return asked_for_credentials(operator) and has_fresh_sign_in(
        operator, now=now, max_age_seconds=_longest_sign_in_max_age(settings)
    )


def check_fresh_web_approval_sign_in(
    operator: Operator,
    settings: Settings,
    *,
    now: float | None = None,
) -> ApprovalAuth:
    """Return the proof for an approve in the web interface, or raise ``401``.

    The console session's token is the proof. It must pass
    :func:`has_fresh_web_approval_sign_in`: the same ``acr`` and age
    checks as :func:`check_fresh_approval_sign_in`, without the client
    check (the console got the token from its own login; the browser
    never holds it). The limit of the request's own risk level and the
    ``destructive`` one-use rule are applied in
    :func:`~meho_backplane.operations.approval_queue.approve_request`. The
    refusal is the same ``401`` challenge, with the console's text; the
    console shows it with a link to a new sign-in.
    """
    auth_time = operator.auth_time
    if auth_time is None or not has_fresh_web_approval_sign_in(operator, settings, now=now):
        structlog.get_logger(__name__).warning(
            "approval_sign_in_not_fresh",
            operator_sub=operator.sub,
            has_auth_time=operator.auth_time is not None,
            approval_client=None,
            asked_for_credentials=asked_for_credentials(operator),
        )
        raise fresh_sign_in_challenge(
            f"fresh_sign_in_required: {WEB_FRESH_SIGN_IN_REMEDIATION}",
            max_age_seconds=settings.fresh_sign_in_max_age_seconds,
        )
    return _approval_auth(operator, settings, channel="web", auth_time=auth_time)
