# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``sudo meho-host company-login``: the company login on install forms 1 and 2 (#8512).

``meho-host`` runs this module in the core pod with ``kubectl exec``::

    python -m meho_backplane.core.company_login_host values <options>
    python -m meho_backplane.core.company_login_host on <options>    (client secret on stdin)
    python -m meho_backplane.core.company_login_host redirect on|off
    python -m meho_backplane.core.company_login_host off
    python -m meho_backplane.core.company_login_host status

``values`` checks the options and prints the Helm values that keep the
setting at the next update; it does not call Keycloak. The other actions
change or read the running Keycloak with the same code as the chart's
``bootstrap`` Job (:mod:`meho_backplane.core.company_login`), so the Job
changes nothing at the next update. Nothing restarts.

It logs in to Keycloak as ``meho-admin`` with the client secret the pod
already has. The client secret of the company login comes on standard input
only. No output holds either secret: an error names the HTTP status, never
Keycloak's own message, which could repeat what it was sent.

Exit code ``0`` when done. ``3`` on a failure, after one ``[FAIL]`` line.
``2`` for a wrong command line. See docs/codebase/linux-server-meho-host.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx

from meho_backplane.core.company_login import (
    CompanyLoginPlan,
    check_company_login,
    ensure_company_login,
    read_company_login,
    set_company_redirect,
    turn_off_company_login,
)
from meho_backplane.core.keycloak import group_lookup
from meho_backplane.core.keycloak_api import (
    REALM,
    Admin,
    HttpAdmin,
    RealmStageError,
    WithoutErrorText,
)
from meho_backplane.settings import get_settings

__all__ = [
    "ALIAS",
    "EXIT_DONE",
    "EXIT_FAILED",
    "KUBE_OBJECT_FIELD",
    "KUBE_OBJECT_NAME",
    "helm_values",
    "main",
]

EXIT_DONE = 0
EXIT_FAILED = 3
#: The short name of the login in Keycloak; part of the redirect address.
ALIAS = "company"
#: The Kubernetes Secret ``meho-host`` writes; the chart's Job reads it.
KUBE_OBJECT_NAME = "meho-company-login"
KUBE_OBJECT_FIELD = "client_secret"
# As long as the Job waits for one Keycloak reply.
_HTTP_TIMEOUT_S = 30.0
# Kubernetes expands $(NAME) and turns $$ into $ in the Job's plan, and YAML
# folds the Unicode line breaks. A text with one of them would change at the
# next update. The last range is bytes that were not UTF-8.
_NOT_KEPT = re.compile(
    "[\x00-\x1f\x7f-\x9f\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}\ufeff\ud800-\udfff]"
    r"|\$\$|\$\("
)
_SUPPORT = "run 'meho-host support-bundle' and send the file to support."
_AGAIN = f"run the command again: it is safe to run twice. If it fails again, {_SUPPORT}"
_ROLE_FIX = (
    "give the Keycloak client meho-admin the role manage-identity-providers once. The steps are "
    "in the form 2 guide, 'Connect Entra ID or authentik'. Then run the command again."
)


class InputError(Exception):
    """A wrong option, as one plain sentence."""


def _say(line: str) -> None:
    print(line, flush=True)


def _fail(problem: str, fix: str) -> int:
    print(f"[FAIL] {problem} Fix: {fix}", file=sys.stderr, flush=True)
    return EXIT_FAILED


def _text(value: str, what: str) -> str:
    if not value.strip():
        raise InputError(f"{what} is empty")
    if value != value.strip() or _NOT_KEPT.search(value):
        raise InputError(
            f"{what} has a space at an end, a control character, '$$' or '$(', which cannot be kept"
        )
    return value


def _address(value: str) -> str:
    address = _text(value, "the discovery address")
    try:
        parts = urlsplit(address)
        host, user, _ = parts.hostname, parts.username, parts.port
    except ValueError:
        raise InputError("the discovery address is not a web address") from None
    # urlsplit lowers the scheme, but the chart takes only "https://" as it is.
    if not address.startswith("https://") or not host or re.search(r"\s", address):
        raise InputError("the discovery address does not start with https:// and a host name")
    if user is not None:
        raise InputError("the discovery address holds a user name or a password")
    return address


def _group_map(lines: Sequence[str]) -> dict[str, str]:
    """``<company group>=<MEHO group>`` lines. The last ``=`` divides the two."""
    found: dict[str, str] = {}
    for line in lines:
        company, divider, meho = line.rpartition("=")
        if not divider:
            raise InputError("a --group is not in the form <company group>=<MEHO group>")
        company = _text(company, "a company group")
        if company in found:
            raise InputError(f"the company group {company} is given twice")
        found[company] = _text(meho, f"the MEHO group of the company group {company}")
    if not found:
        raise InputError("no --group is given, so nobody would get a MEHO group")
    return found


def _plan(args: argparse.Namespace) -> CompanyLoginPlan:
    return CompanyLoginPlan(
        enabled=True,
        alias=ALIAS,
        display_name=_text(args.name, "the name of the login"),
        discovery_url=_address(args.discovery_url),
        client_id=_text(args.client_id, "the client ID"),
        groups_claim=_text(args.groups_claim, "the groups claim"),
        group_map=_group_map(args.group),
        auto_redirect=args.auto_redirect == "on",
    )


def helm_values(plan: CompanyLoginPlan) -> dict[str, Any]:
    """The Helm values from which the chart renders this plan again."""
    company = {
        "enabled": True,
        "alias": plan.alias,
        "displayName": plan.display_name,
        "discoveryUrl": plan.discovery_url,
        "clientId": plan.client_id,
        "clientSecret": {"secretName": KUBE_OBJECT_NAME, "secretKey": KUBE_OBJECT_FIELD},
        "scopes": plan.scopes,
        "groupsClaim": plan.groups_claim,
        "groupMap": plan.group_map,
        "autoRedirect": plan.auto_redirect,
    }
    return {"coreKeycloak": {"companyLogin": company}}


def _read_secret() -> str:
    secret = sys.stdin.read().rstrip("\r\n")
    if not secret or re.search(r"\s", secret):
        raise InputError("the client secret is empty or holds a space or a line break")
    return secret


def _stopped(exc: RealmStageError, *, changed: bool) -> int:
    """One ``[FAIL]`` line for a Keycloak call that failed."""
    if changed:
        fix = _ROLE_FIX if "HTTP 403" in str(exc) else _AGAIN
        return _fail(f"{exc}. A part of the change may be made.", fix)
    if "HTTP 403" in str(exc):
        return _fail(f"{exc}. Nothing was changed.", _ROLE_FIX)
    return _fail(
        f"{exc}. Nothing was changed.",
        "check the discovery address and the MEHO group names. This machine must reach the "
        "address, and a public CA must have signed its certificate. Then run the command again.",
    )


async def _on(admin: Admin, plan: CompanyLoginPlan, secret: str) -> int:
    groups = group_lookup(admin)
    try:
        await check_company_login(admin, plan, groups)
    except RealmStageError as exc:
        return _stopped(exc, changed=False)
    try:
        await ensure_company_login(admin, plan, secret, groups)
    except RealmStageError as exc:
        return _stopped(exc, changed=True)
    _say(f"[ok]   Keycloak has the company login {plan.display_name}")
    return EXIT_DONE


async def _redirect(admin: Admin, on: bool) -> int:
    try:
        done = await set_company_redirect(admin, ALIAS, on)
    except RealmStageError as exc:
        return _stopped(exc, changed=True)
    if not done:
        return _fail(
            "Keycloak has no company login that is on. Nothing was changed.",
            "turn it on first: sudo meho-host company-login on",
        )
    if on:
        _say("[ok]   Keycloak sends everyone straight to the company login")
    else:
        _say("[ok]   Keycloak shows its own login page, with a button for the company login")
    return EXIT_DONE


async def _off(admin: Admin) -> int:
    try:
        found = await turn_off_company_login(admin, ALIAS, group_lookup(admin))
    except RealmStageError as exc:
        return _stopped(exc, changed=True)
    if not found:
        _say("[ok]   Keycloak has no company login")
        return EXIT_DONE
    _say("[ok]   nobody can log in with the company login, and Keycloak shows its password form")
    _say(
        "[ok]   the people who came in through it are out of the MEHO groups it gave. A login "
        "that still runs loses its access within a few minutes"
    )
    _say(
        "[note] their accounts and the settings of the login stay in Keycloak, turned off. A "
        "person who also has a Keycloak password keeps the MEHO groups"
    )
    return EXIT_DONE


async def _status(admin: Admin) -> int:
    try:
        state = await read_company_login(admin, ALIAS)
    except RealmStageError as exc:
        fix = _ROLE_FIX if "HTTP 403" in str(exc) else _AGAIN
        return _fail(f"cannot tell whether the company login is on: {exc}.", fix)
    if state is None:
        _say("Company login:      off, never set up")
        return EXIT_DONE
    _say(f"Company login:      {'on' if state.enabled else 'off'}")
    _say(f"Discovery address:  {state.discovery_url or 'not known'}")
    _say(f"Client ID:          {state.client_id}")
    for company, meho in state.group_map.items():
        _say(f"Group:              {company} -> {meho}")
    _say(f"Automatic redirect: {'on' if state.auto_redirect else 'off'}")
    return EXIT_DONE


async def _act(admin: Admin, args: argparse.Namespace, secret: str) -> int:
    if args.action == "on":
        return await _on(admin, _plan(args), secret)
    if args.action == "redirect":
        return await _redirect(admin, args.value == "on")
    if args.action == "off":
        return await _off(admin)
    return await _status(admin)


async def _run(keycloak: Admin, args: argparse.Namespace, admin_secret: str, client_id: str) -> int:
    admin = WithoutErrorText(keycloak)
    try:
        secret = _read_secret() if args.action == "on" else ""
        if args.action == "on":
            _plan(args)
    except InputError as exc:
        return _fail(f"{exc}. Nothing was changed.", "correct it, and run the command again.")
    try:
        logged_in = await admin.login(REALM, client_id, admin_secret)
    except RealmStageError as exc:
        return _fail(f"{exc}. Nothing was changed.", _AGAIN)
    if not logged_in:
        return _fail(f"Keycloak refused the login of {client_id}. Nothing was changed.", _SUPPORT)
    return await _act(admin, args, secret)


async def _main(args: argparse.Namespace) -> int:
    settings = get_settings()
    suffix = f"/admin/realms/{REALM}"
    admin_url = settings.keycloak_admin_url.rstrip("/")
    secret = settings.keycloak_admin_client_secret.get_secret_value()
    if not admin_url.endswith(suffix) or not secret or not settings.keycloak_admin_client_id:
        return _fail(
            f"the MEHO core has no Keycloak admin login for realm {REALM}. Nothing was changed.",
            _SUPPORT,
        )
    async with httpx.AsyncClient(
        base_url=admin_url[: -len(suffix)], timeout=_HTTP_TIMEOUT_S
    ) as http:
        return await _run(HttpAdmin(http), args, secret, settings.keycloak_admin_client_id)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m meho_backplane.core.company_login_host")
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("values", "on"):
        action = actions.add_parser(name, allow_abbrev=False)
        action.add_argument("--discovery-url", required=True)
        action.add_argument("--client-id", required=True)
        action.add_argument("--group", action="append", default=[])
        action.add_argument("--groups-claim", default="groups")
        action.add_argument("--name", default="Company account")
        action.add_argument("--auto-redirect", choices=("on", "off"), default="off")
    actions.add_parser("redirect").add_argument("value", choices=("on", "off"))
    actions.add_parser("off")
    actions.add_parser("status")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if args.action != "values":
        return asyncio.run(_main(args))
    try:
        values = helm_values(_plan(args))
    except InputError as exc:
        return _fail(f"{exc}. Nothing was changed.", "correct it, and run the command again.")
    # One key per line: meho-host changes only the line autoRedirect.
    print(json.dumps(values, indent=2, ensure_ascii=False))
    return EXIT_DONE


if __name__ == "__main__":
    sys.exit(main())
