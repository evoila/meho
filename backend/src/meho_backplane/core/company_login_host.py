# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``sudo meho-host company-login``: the company login on install forms 1 and 2 (#8512).

``meho-host`` runs this module in the core pod with ``kubectl exec``::

    python -m meho_backplane.core.company_login_host values <options>
    python -m meho_backplane.core.company_login_host on <who> <options>  (client secret on stdin)
    python -m meho_backplane.core.company_login_host redirect <who> on|off
    python -m meho_backplane.core.company_login_host off <who>
    python -m meho_backplane.core.company_login_host status

``<who>`` is ``--by <linux user> --host <host>``, for the audit. ``on``,
``redirect`` and ``off`` report success only after their audit rows are
committed (:mod:`meho_backplane.core.company_login_audit`).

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
import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx

from meho_backplane.core.company_login import (
    CompanyLoginPlan,
    GroupLookup,
    check_company_login,
    company_login_lines,
    ensure_company_login,
    read_company_login,
    set_company_redirect,
    turn_off_company_login,
)
from meho_backplane.core.company_login_audit import (
    Change,
    WriteWatch,
    check_database,
    tenants_of_groups,
    write_audit_rows,
)
from meho_backplane.core.keycloak import group_lookup
from meho_backplane.core.keycloak_api import (
    REALM,
    Admin,
    HttpAdmin,
    RealmStageError,
    WithoutErrorText,
)
from meho_backplane.db.engine import dispose_engine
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


def _stopped(problem: str, *, action: str, changed: bool) -> int:
    """One ``[FAIL]`` line for a Keycloak call that failed."""
    if "HTTP 403" in problem:
        fix = _ROLE_FIX
    elif action == "on" and not changed:
        fix = (
            "check the discovery address and the MEHO group names. This machine must reach the "
            "address, and a public CA must have signed its certificate. Then run the command "
            "again."
        )
    else:
        fix = _AGAIN
    done = "A part of the change may be made." if changed else "Nothing was changed."
    return _fail(f"{problem}. {done}", fix)


async def _on(admin: Admin, plan: CompanyLoginPlan, secret: str, groups: GroupLookup) -> list[str]:
    await ensure_company_login(admin, plan, secret, groups)
    return [f"[ok]   Keycloak has the company login {plan.display_name}"]


async def _redirect(admin: Admin, on: bool) -> list[str] | None:
    if not await set_company_redirect(admin, ALIAS, on):
        return None
    if on:
        return ["[ok]   Keycloak sends everyone straight to the company login"]
    return ["[ok]   Keycloak shows its own login page, with a button for the company login"]


async def _off(admin: Admin, groups: GroupLookup) -> list[str]:
    if not await turn_off_company_login(admin, ALIAS, groups):
        return ["[ok]   Keycloak has no company login"]
    return [
        "[ok]   nobody can log in with the company login, and Keycloak shows its password form",
        (
            "[ok]   the people who came in through it are out of the MEHO groups it gave, and "
            "Keycloak ended their logins. MEHO refuses them within a few minutes"
        ),
        (
            "[note] their accounts and the settings of the login stay in Keycloak, turned off. A "
            "local account that was linked to the login keeps its password and its MEHO groups"
        ),
    ]


async def _prepare(
    admin: Admin, args: argparse.Namespace, plan: CompanyLoginPlan | None, groups: GroupLookup
) -> Change:
    """Every check of a run, and what its audit rows need. Writes nothing."""
    settings: dict[str, Any] = {}
    if plan is not None:
        await check_company_login(admin, plan, groups)
        settings = {
            # A query part is not kept: nobody can say what a site puts there.
            "discovery_url": re.split(r"[?#]", plan.discovery_url)[0],
            "client_id": plan.client_id,
            "groups_claim": plan.groups_claim,
            "auto_redirect": plan.auto_redirect,
        }
    elif args.action == "redirect":
        settings = {"auto_redirect": args.value == "on"}
    before, unfinished = await company_login_lines(admin, ALIAS)
    after = before if args.action == "redirect" else {}
    if plan is not None:
        after = plan.group_map
    names = {name.lstrip("/") for name in (*before.values(), *after.values())} | unfinished
    return Change(
        action=args.action,
        by=args.by,
        host=args.host,
        settings=settings,
        before=before,
        after={company: name.lstrip("/") for company, name in after.items()},
        tenants=await tenants_of_groups(admin, groups, names),
    )


async def _change(keycloak: Admin, args: argparse.Namespace, secret: str) -> int:
    """``on``, ``redirect`` or ``off``: check, change Keycloak, write the audit rows, report."""
    started = time.monotonic()
    admin = WriteWatch(keycloak)
    groups = group_lookup(admin)
    plan = _plan(args) if args.action == "on" else None
    try:
        change = await _prepare(admin, args, plan, groups)
    except RealmStageError as exc:
        return _stopped(str(exc), action=args.action, changed=False)
    try:
        await check_database()
    except Exception as exc:
        return _fail(
            "cannot reach the MEHO database, so no audit row could be written: "
            f"{type(exc).__name__}. Nothing was changed.",
            _SUPPORT,
        )
    problem = ""
    lines: list[str] | None = []
    try:
        if plan is not None:
            lines = await _on(admin, plan, secret, groups)
        elif args.action == "redirect":
            lines = await _redirect(admin, args.value == "on")
        else:
            lines = await _off(admin, groups)
    except RealmStageError as exc:
        problem = str(exc)
    if lines is None:
        return _fail(
            "Keycloak has no company login that is on. Nothing was changed.",
            "turn it on first: sudo meho-host company-login on",
        )
    if problem and not (admin.changed or admin.uncertain):
        return _stopped(problem, action=args.action, changed=False)
    try:
        audit_ids = await write_audit_rows(
            change,
            changed=admin.changed,
            uncertain=admin.uncertain,
            failed=bool(problem),
            duration_ms=(time.monotonic() - started) * 1000,
        )
    except Exception as exc:
        stopped = f"{problem}. " if problem else ""
        return _fail(
            f"{stopped}The change was made or may have been made, but the audit row could not be "
            f"written ({type(exc).__name__}).",
            f"run the command again, so the audit holds the change. If it fails again, {_SUPPORT}",
        )
    for line in lines:
        _say(line)
    rows = "audit row" if len(audit_ids) == 1 else "audit rows (one per tenant)"
    _say(
        f"[ok]   wrote {rows} {', '.join(str(i) for i in audit_ids)}: {args.by} on {args.host} "
        f"ran company-login {args.action}"
    )
    if problem:
        return _stopped(problem, action=args.action, changed=True)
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
    if args.action == "status":
        return await _status(admin)
    return await _change(admin, args, secret)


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
    try:
        async with httpx.AsyncClient(
            base_url=admin_url[: -len(suffix)], timeout=_HTTP_TIMEOUT_S
        ) as http:
            return await _run(HttpAdmin(http), args, secret, settings.keycloak_admin_client_id)
    finally:
        await dispose_engine()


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
    actions.add_parser("redirect", allow_abbrev=False).add_argument("value", choices=("on", "off"))
    actions.add_parser("off", allow_abbrev=False)
    actions.add_parser("status")
    for name in ("on", "redirect", "off"):
        action = actions.choices[name]
        action.add_argument("--by", required=True, help="the Linux user who ran meho-host")
        action.add_argument("--host", required=True, help="the host name of the machine")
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
