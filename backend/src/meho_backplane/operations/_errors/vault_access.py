# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Results for a Vault policy that refuses a read or a write, and for a
missing write capability.

Part of :mod:`meho_backplane.operations._errors`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from meho_backplane.auth.store_errors import (
    STORE_REFUSED_TEXT,
    log_store_error,
)
from meho_backplane.connectors import OperationResult
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
)
from meho_backplane.operations._cli_hint import escape_hint_value, format_meho_command
from meho_backplane.operations._errors.common import _sanitize_free_text

#: HTTP methods with which hvac changes a secret.
_VAULT_WRITE_METHODS = frozenset({"PUT", "POST", "PATCH", "DELETE"})

#: Pattern matching a tenant UUID segment inside a Vault KV path (with or without scheme).
_TENANT_PATH_UUID_RE = re.compile(
    r"(?:^|[:/])(?:tenants/|tenant-)"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?:/|$)"
)

#: Pattern matching modern (``hvs.``/``hvb.``/``hvr.``) and legacy (``s.``/``b.``/``r.``)
#: HashiCorp Vault / OpenBao tokens embedded in a path or target name, including prefixed forms
#: like ``prod_hvs....`` or ``prod_s....``.
_VAULT_TOKEN_RE = re.compile(
    r"(?:hv[sbr]\.[A-Za-z0-9_-]{16,}|(?:^|[^A-Za-z0-9])[sbr]\.[A-Za-z0-9_-]{16,})"
)


def _tenant_id_from_expected_ref(expected_secret_ref: str | None) -> UUID | None:
    """Extract the caller's tenant UUID from *expected_secret_ref* when present."""
    if not expected_secret_ref:
        return None
    match = _TENANT_PATH_UUID_RE.search(expected_secret_ref)
    if match is None:
        return None
    try:
        return UUID(match.group(1))
    except ValueError:
        return None


def _is_other_tenant_path(
    path: str,
    *,
    caller_tenant_id: UUID | None,
    refused_by_tenant_scope: bool,
) -> bool:
    """Return True when *path* names a tenant UUID other than *caller_tenant_id*."""
    # Strip any leading credential scheme (e.g. ``vault:tenants/...``) before matching.
    bare_path = path.split(":", 1)[1] if ":" in path.split("/", 1)[0] else path
    matches = list(_TENANT_PATH_UUID_RE.finditer(bare_path))
    if not matches:
        return False
    if caller_tenant_id is None:
        return refused_by_tenant_scope
    caller_str = str(caller_tenant_id).lower()
    return any(m.group(1).lower() != caller_str for m in matches)


def safe_target_name_for_output(name: Any) -> str:
    """Return *name* when safe to echo in errors/extras, else a placeholder."""
    if not isinstance(name, str) or not name:
        return "the target"
    if _VAULT_TOKEN_RE.search(name):
        return "[REDACTED:secret]"
    if _sanitize_free_text(name) != name:
        return "[REDACTED:secret]"
    return name


def _has_unsafe_path_syntax(path: str) -> bool:
    """Return True when *path* uses dot segments, percent-encoding, or backslashes."""
    if "%" in path or "\\" in path:
        return True
    bare = path.split(":", 1)[1] if ":" in path.split("/", 1)[0] else path
    return any(seg in (".", "..") for seg in bare.split("/"))


def _safe_path_for_output(
    path: Any,
    *,
    caller_tenant_id: UUID | None,
    refused_by_tenant_scope: bool,
) -> str | None:
    """Return *path* when safe to show, or ``None`` for another tenant's path or a secret."""
    if not isinstance(path, str) or not path:
        return None
    if _has_unsafe_path_syntax(path):
        return None
    if _is_other_tenant_path(
        path,
        caller_tenant_id=caller_tenant_id,
        refused_by_tenant_scope=refused_by_tenant_scope,
    ):
        return None
    if _VAULT_TOKEN_RE.search(path):
        return None
    sanitized = _sanitize_free_text(path)
    if sanitized != path:
        return None
    return path


def _vault_path_of(exc: BaseException) -> str | None:
    """Return the Vault API path hvac names in *exc*, without the address.

    hvac keeps the full request URL (``https://<vault>/v1/<path>``) on
    ``exc.url``. Only ``<path>`` is returned, so an answer can name the
    refused path without the Vault address. ``None`` when there is no URL.
    """
    url = getattr(exc, "url", None)
    if not isinstance(url, str) or not url:
        return None
    path = urlsplit(url).path
    if path.startswith("/v1/"):
        path = path[len("/v1/") :]
    path = path.strip("/")
    return path or None


def result_connector_vault_forbidden(
    op_id: str,
    exc: BaseException,
    target: Any,
    duration_ms: float,
    expected_secret_ref: str | None = None,
    *,
    check_runner: bool | None = None,
    tenant_id: UUID | None = None,
    hide_secret_ref: bool = False,
) -> OperationResult:
    """Vault or MEHO's tenant folder check refused a secret read/write during dispatch.

    Two distinct causes produce two distinct texts under the same
    ``connector_vault_forbidden`` error code:

    * **MEHO's own tenant folder check** (``refused_by == "tenant_scope"``,
      raised before Vault was asked) — states that MEHO's own tenant folder
      check refused the path and points at this tenant's folder convention.
    * **Vault itself refused the request** (``refused_by == "vault"``, hvac
      ``Forbidden``) — states that Vault denied the read/write for the login
      kind MEHO used (``a person or agent`` or ``the check runner``) and does
      not guess a tenant-folder rule.

    No secret, token, Vault address, raw hvac text, or full Vault path of
    another tenant appears in the returned text or ``extras``. Every Vault
    refusal logs the store's text as ``vault_request_failed``.
    """
    log_store_error(exc, op_id=op_id)
    own_ref = isinstance(exc, TargetSecretForbiddenError)
    if isinstance(exc, TargetSecretForbiddenError):
        raw_secret_ref: Any = exc.secret_ref
        target_name = exc.target_name
        refused_by = exc.refused_by
        is_check_runner = exc.check_runner if check_runner is None else check_runner
        # The stable class name of the underlying error, not the loader's wrapper.
        exception_class = type(exc.__cause__ or exc).__name__
    else:
        raw_secret_ref = getattr(target, "secret_ref", None)
        target_name = getattr(target, "name", None) or "the target"
        refused_by = "tenant_scope" if type(exc).__name__ == "VaultTenantScopeError" else "vault"
        is_check_runner = bool(check_runner)
        exception_class = type(exc).__name__

    caller_tenant_id = tenant_id or _tenant_id_from_expected_ref(expected_secret_ref)
    refused_by_tenant_scope = refused_by == "tenant_scope"
    safe_target_name = escape_hint_value(safe_target_name_for_output(target_name))
    safe_secret_ref = _safe_path_for_output(
        raw_secret_ref,
        caller_tenant_id=caller_tenant_id,
        refused_by_tenant_scope=refused_by_tenant_scope,
    )
    safe_expected_secret_ref = _safe_path_for_output(
        expected_secret_ref,
        caller_tenant_id=caller_tenant_id,
        refused_by_tenant_scope=False,
    )
    login_kind = "the check runner" if is_check_runner else "a person or agent"

    # Call-time import: ``tenant_paths`` pulls in the Vault ops module.
    from meho_backplane.connectors.vault.tenant_paths import secret_ref_matches

    derived = secret_ref_matches(
        str(raw_secret_ref) if raw_secret_ref else None, expected_secret_ref
    )
    extras: dict[str, Any] = {
        "error_code": "connector_vault_forbidden",
        "secret_ref_derived": derived,
        "exception_class": exception_class,
    }
    if not hide_secret_ref:
        extras["secret_ref"] = safe_secret_ref
        extras["expected_secret_ref"] = safe_expected_secret_ref
    own_line, cmd = format_meho_command(
        "targets update",
        value_label="target name",
        value=safe_target_name_for_output(target_name),
        suffix="--secret-ref <path>",
    )
    if refused_by_tenant_scope:
        expected_phrase = (
            f"{safe_expected_secret_ref!r} on the 'secret' mount"
            if (not hide_secret_ref and safe_expected_secret_ref is not None)
            else "'tenants/<tenant_id>/<name>' on the 'secret' mount"
        )
        reason_text = getattr(exc, "reason", None)
        path_could_move = isinstance(reason_text, str) and "'..'" in reason_text
        if hide_secret_ref:
            cause = (
                "because the path has a '.' or '..' segment, a '%' or a backslash"
                if path_could_move
                else "because it is outside this tenant's Vault folder"
            )
            summary = (
                f"connector_vault_forbidden: MEHO's tenant folder check refused "
                f"the credential path for {safe_target_name} before Vault was asked "
                f"{cause}. Ask an operator to store the credential under this "
                f"tenant's Vault folder and update the target's secret_ref, then "
                f"retry. See docs/codebase/connectors-vault-tenant-scope.md for the "
                f"tenant folder rules and docs/codebase/error-message-shape.md for "
                f"the dispatch error convention."
            )
        elif path_could_move:
            update_step = (
                f"and update the target's secret_ref ({cmd}), then retry. "
                if cmd is not None
                else f"and update the target's secret_ref, then retry.{own_line}"
            )
            summary = (
                f"connector_vault_forbidden: MEHO's tenant folder check refused "
                f"the credential path for {safe_target_name} before Vault was asked "
                f"because the path has a '.' or '..' segment, a '%' or a backslash. "
                f"To fix, store the credential under {expected_phrase} {update_step}"
                f"See docs/codebase/connectors-vault-tenant-scope.md for the "
                f"tenant folder rules and docs/codebase/error-message-shape.md for "
                f"the dispatch error convention."
            )
        else:
            ref_part = f" ({safe_secret_ref!r})" if safe_secret_ref else ""
            update_step = (
                f"and update the target's secret_ref ({cmd}), then retry. "
                if cmd is not None
                else f"and update the target's secret_ref, then retry.{own_line}"
            )
            summary = (
                f"connector_vault_forbidden: MEHO's tenant folder check refused "
                f"the credential path{ref_part} for {safe_target_name} before Vault was "
                f"asked because it is outside this tenant's Vault folder. To fix, "
                f"store the credential under {expected_phrase} {update_step}"
                f"See docs/codebase/connectors-vault-tenant-scope.md for the "
                f"tenant folder rules and docs/codebase/error-message-shape.md for "
                f"the dispatch error convention."
            )
    elif own_ref and derived:
        if hide_secret_ref:
            summary = (
                f"connector_vault_forbidden: Vault denied the credential read for "
                f"{safe_target_name} for {login_kind} login (permission denied). The "
                f"target's secret uses the default path MEHO builds from the target "
                f"name, and Vault's policy for that login did not allow reading that "
                f"path. Ask an operator to store the credential at a path that login "
                f"may read and update the target's secret_ref, then retry. Do NOT "
                f"widen the backplane's Vault policy — it is deploy-owned and "
                f"re-applied on every upgrade. See "
                f"docs/codebase/error-message-shape.md for the dispatch error "
                f"convention."
            )
        else:
            shown_ref = repr(safe_secret_ref) if safe_secret_ref else "the default path"
            update_step = (
                f"run {cmd} and retry. "
                if cmd is not None
                else f"update the target's secret_ref and retry.{own_line}"
            )
            summary = (
                f"connector_vault_forbidden: Vault denied the credential read for "
                f"{safe_target_name} for {login_kind} login (permission denied). The "
                f"secret_ref {shown_ref} is the default path MEHO builds from the "
                f"target name. MEHO set it when the target was added without a "
                f"secret_ref, or a person set the same path. Vault's policy for "
                f"that login did not allow reading that path. To fix, store the "
                f"credential at another path that login may read (not {shown_ref}), "
                f"then {update_step}Do NOT widen the backplane's Vault policy — it is "
                f"deploy-owned and re-applied on every upgrade. See "
                f"docs/codebase/error-message-shape.md for the dispatch error "
                f"convention."
            )
    elif own_ref:
        if hide_secret_ref:
            summary = (
                f"connector_vault_forbidden: Vault denied the credential read for "
                f"{safe_target_name} for {login_kind} login (permission denied). "
                f"Vault's policy for that login did not allow reading the target's "
                f"secret. Ask an operator to store the credential at a path that "
                f"login may read and update the target's secret_ref, then retry. "
                f"Do NOT widen the backplane's Vault policy — it is deploy-owned "
                f"and re-applied on every upgrade. See "
                f"docs/codebase/error-message-shape.md for the dispatch error "
                f"convention."
            )
        else:
            ref_clause = repr(safe_secret_ref) if safe_secret_ref else "the target's secret_ref"
            update_step = (
                f"and update the target's secret_ref ({cmd}), then retry. "
                if cmd is not None
                else f"and update the target's secret_ref, then retry.{own_line}"
            )
            summary = (
                f"connector_vault_forbidden: Vault denied the credential read for "
                f"{safe_target_name} for {login_kind} login (permission denied). Vault's "
                f"policy for that login did not allow reading {ref_clause}. To fix, "
                f"check which paths Vault allows that login to read, or store the "
                f"credential at a path that login may read {update_step}"
                f"Do NOT widen the backplane's Vault policy — it is "
                f"deploy-owned and re-applied on every upgrade. See "
                f"docs/codebase/error-message-shape.md for the dispatch error "
                f"convention."
            )
    elif raw_secret_ref:
        refused_path = _safe_path_for_output(
            _vault_path_of(exc),
            caller_tenant_id=caller_tenant_id,
            refused_by_tenant_scope=False,
        )
        if not hide_secret_ref:
            extras["refused_path"] = refused_path
        refused = (
            "the target's secret"
            if hide_secret_ref
            else (repr(refused_path) if refused_path else "a Vault path")
        )
        # hvac keeps the request method on the error: PUT, POST, PATCH and
        # DELETE change a secret, the rest read it.
        method = str(getattr(exc, "method", None) or "").upper()
        action = "write" if method in _VAULT_WRITE_METHODS else "read"
        summary = (
            f"connector_vault_forbidden: Vault refused to {action} {refused} for "
            f"this operation on {safe_target_name} for {login_kind} login (permission "
            f"denied). This is not the target's own secret_ref: the operation "
            f"{action}s a second Vault path, and Vault's policy for that login "
            f"does not let MEHO {action} it. Check the path the operation names "
            f"(for example in its parameters) and use a path that login may "
            f"{action}. Do NOT widen the backplane's Vault policy — it is "
            f"deploy-owned and re-applied on every upgrade. See "
            f"docs/codebase/error-message-shape.md for the dispatch error "
            f"convention."
        )
    else:
        summary = (
            f"connector_vault_forbidden: Vault denied this operation "
            f"(permission denied) for {login_kind} login (under the operator's "
            f"identity). Vault's policy for that login did not allow this "
            f"request. Check the requested path against Vault's policy for that "
            f"login. See docs/codebase/error-message-shape.md for the dispatch "
            f"error convention."
        )
        # Target-less denial: name only the requested path when safe, never the
        # store's text or address or another tenant's path.
        requested_path = _safe_path_for_output(
            _vault_path_of(exc),
            caller_tenant_id=caller_tenant_id,
            refused_by_tenant_scope=False,
        )
        if not hide_secret_ref and requested_path:
            summary = f"{summary} The requested path is {requested_path!r}."
        extras["exception_message"] = STORE_REFUSED_TEXT
    return OperationResult(
        status="error",
        op_id=op_id,
        error=summary,
        duration_ms=duration_ms,
        extras=extras,
    )


#: Setup-doc anchor the write-identity-forbidden remediation points at.
#: Kept as a module constant so the operator-facing text and the machine
#: ``extras["doc_ref"]`` stay single-sourced.
_VAULT_WRITE_POLICY_DOC = "docs/cross-repo/connector-vault-policy.md"


def _vault_write_target_clause(target_name: str | None, vault_role: str | None) -> str:
    """Name the acting vault target and its role, or ``""`` when unknown (#3716)."""
    if not target_name:
        return ""
    if vault_role:
        return f" It was dispatched on target {target_name!r} under vault_role {vault_role!r}."
    return (
        f" It was dispatched on target {target_name!r}, which sets no vault_role "
        f"override, so the role came from the deployment's fallback chain "
        f"(for a check run: the check-runner role, or the global default when "
        f"it is unset; otherwise: the per-tenant role, then the global default)."
    )


def result_connector_vault_write_forbidden(
    op_id: str,
    exc: BaseException,
    duration_ms: float,
    *,
    write_path: str | None,
    identity_hint: str | None = None,
    target_name: str | None = None,
    vault_role: str | None = None,
    hide_secret_ref: bool = False,
) -> OperationResult:
    """A KV-v2 write was denied by Vault RBAC (post-approval write-identity gap).

    #2331 (Initiative #2364). The write-side sibling of
    :func:`result_connector_vault_forbidden` (#2091). The four-eyes flow
    can succeed end to end — park → approve → re-dispatch — and the write
    still fails at Vault's ACL because the identity the connector dispatches
    with lacks the required capability on the path the op authorizes against
    (``create``/``update`` on ``<mount>/data/<path>`` for ``put``,
    ``read``/``update`` there for ``patch`` — #4831,
    ``update`` on ``<mount>/delete/<path>`` for the ``vault.kv.delete``
    version soft-delete — #3274; ``read``/``delete`` on
    ``<mount>/metadata/<path>`` for the permanent
    ``vault.kv.metadata.delete`` — #3424). Routing that denial through the
    read-oriented :func:`result_connector_vault_forbidden` mis-describes it:
    that builder talks about a target's ``secret_ref`` being outside the
    readable per-tenant subtree, which does not apply to a typed
    ``vault.kv.*`` write (the write authorizes against the operator's own
    templated write path, not a target credential read). This builder names
    the **write** cause instead — the exact path Vault denied, the acting
    identity, the write-policy stanza to add — so the operator sees the
    actionable problem rather than a bare ``permission denied`` or a
    misleading read-path diagnosis.

    Unlike the read builder there is no ``secret_ref`` to fabricate: the
    path is the op's own authorization path (rendered by the caller via
    :func:`~meho_backplane.connectors.vault.ops.vault_kv_write_target_path`),
    and the identity hint is the dispatching / reviewing operator's ``sub``.
    The remediation names two fixes, cheapest first (#3716). The write runs
    under the operator's token logged in with the dispatch target's
    ``extras["vault_role"]`` (#3274), so the first fix is to check that role
    and run the same write on a vault target whose role can already write
    the path — no policy change. Only when no such target exists does it
    point at the write-capability stanza (§6.1) and the
    ``sys/capabilities-self`` probe (§6.2), and repeat the
    do-NOT-widen-the-shared-policy warning: the grant is per-operator
    templated, not a role-wide widen. ``target_name`` / ``vault_role`` name
    the acting target and its role in the text when the caller knows them.

    ``extras`` carries the machine-usable fields
    (``error_code`` / ``path`` / ``identity_hint`` / ``doc_ref`` /
    ``exception_class`` / ``exception_message``) so an agent can branch on
    the write-identity gap without re-parsing the text (#1141 convention).
    ``exception_message`` is a sentence MEHO wrote. The store's text goes
    to the server log as ``vault_request_failed``.
    """
    log_store_error(exc, op_id=op_id)
    path_clause = f" on {write_path!r}" if (write_path and not hide_secret_ref) else ""
    identity_clause = (
        f" The write dispatched under identity {identity_hint!r}." if identity_hint else ""
    )
    target_clause = _vault_write_target_clause(target_name, vault_role)
    # #3274: the capability + path kind is op-aware. A version soft-delete
    # (``vault.kv.delete``) authorizes with ``update`` on the ``/delete/``
    # path; ``put`` with ``create``/``update`` on the ``/data/`` path; ``patch``
    # reads before it writes, so ``read``/``update`` there (#4831). Keep the
    # message consistent with the ``write_path`` rendered by
    # ``vault_kv_write_target_path`` so the two never disagree. The permanent
    # delete (#3424) reads and deletes on the ``/metadata/`` path.
    if op_id == "vault.kv.delete":
        capability_clause = "lacks 'update' on that delete path"
    elif op_id == "vault.kv.metadata.delete":
        capability_clause = "lacks 'read' or 'delete' on that metadata path"
    elif op_id == "vault.kv.patch":
        capability_clause = "lacks 'read'/'update' on that data path"
    else:
        capability_clause = "lacks 'create'/'update' on that data path"
    summary = (
        f"vault_write_identity_forbidden: Vault denied the KV-v2 write{path_clause} "
        f"(permission denied). The approval handshake succeeded, but the identity "
        f"the connector dispatched the write with {capability_clause}.{identity_clause}"
        f"{target_clause} "
        f"This is a deploy write-identity gap, not a bug in the approve→execute flow. "
        f"Fix it in this order: (1) check the target's vault_role — the write runs "
        f"under the operator's token and the vault_role of the target it is "
        f"dispatched on, so another registered vault target may already hold this "
        f"path under a broader role; dispatch the same write there (no policy "
        f"change). (2) Otherwise add the per-operator write-capability stanza (§6.1) "
        f"so the dispatching/reviewing operator's token can write the path, and "
        f"verify it with the 'sys/capabilities-self' probe (§6.2). Do NOT widen the "
        f"backplane's shared Vault policy — the write grant is per-operator "
        f"templated. See {_VAULT_WRITE_POLICY_DOC} §6 for the write-identity contract."
    )
    extras: dict[str, Any] = {
        "error_code": "vault_write_identity_forbidden",
        "identity_hint": identity_hint,
        "doc_ref": f"{_VAULT_WRITE_POLICY_DOC}#6-kv-v2-write-surface",
        "exception_class": type(exc).__name__,
        "exception_message": STORE_REFUSED_TEXT,
    }
    if not hide_secret_ref:
        extras["path"] = write_path
    return OperationResult(
        status="error",
        op_id=op_id,
        error=summary,
        duration_ms=duration_ms,
        extras=extras,
    )


def result_write_capability_denied(
    op_id: str, preflight: Mapping[str, Any], duration_ms: float
) -> OperationResult:
    """Park refused: the park-time permission check says the write will fail (#3542).

    The op needs approval, and its park-time permission preflight
    (``vault.kv.*`` writes probe ``sys/capabilities-self``) returned
    ``will_be_denied: true``. Parking it would ask a person to approve a
    write that the identity cannot perform, so MEHO refuses instead: no
    approval row is written and the caller gets this result to fix the
    write grant and call again. ``status`` is ``"denied"`` with a distinct
    ``error_code``.

    *preflight* is the secret-free preflight dict (capability names, path,
    reason). Its ``granted`` / ``required`` / ``path`` / ``reason`` fields
    ride in ``extras`` next to the ``doc_ref`` for the write policy. The
    ``reason`` may hold a probe exception class or a target lookup problem,
    so it goes through :func:`_sanitize_free_text`. A check that is not a
    Vault check sets ``remediation`` (the next step) and ``doc_ref``; without
    them the text points at the Vault write policy.
    """
    path = preflight.get("path")
    granted = list(preflight.get("granted") or [])
    required = list(preflight.get("required") or [])
    reason = preflight.get("reason")
    reason = _sanitize_free_text(str(reason)) if reason else None
    detail = f" on {path!r}" if path else ""
    if required:
        detail += f" (needs {required}, has {granted})"
    if reason:
        detail += f" (check result: {reason})"
    # A check of another vendor names its own next step and doc.
    remediation = preflight.get("remediation")
    doc_ref = preflight.get("doc_ref")
    if not isinstance(remediation, str) or not remediation:
        remediation = (
            f"Add the write grant (see {_VAULT_WRITE_POLICY_DOC} section 6), "
            "then call the operation again."
        )
    if not isinstance(doc_ref, str) or not doc_ref:
        doc_ref = f"{_VAULT_WRITE_POLICY_DOC}#6-kv-v2-write-surface"
    summary = (
        f"write_capability_denied: the identity this write runs under cannot "
        f"perform it{detail}. MEHO did not create an approval request, because "
        f"the write would fail after approval. {remediation}"
    )
    return OperationResult(
        status="denied",
        op_id=op_id,
        error=f"denied: {summary}",
        duration_ms=duration_ms,
        extras={
            "error_code": "write_capability_denied",
            "path": path,
            "granted": granted,
            "required": required,
            "reason": reason,
            "doc_ref": doc_ref,
        },
    )
