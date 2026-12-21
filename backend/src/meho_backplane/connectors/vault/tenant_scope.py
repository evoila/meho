# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Application-layer tenant-scope guard for the agent-supplied ``vault.kv.*`` ops.

#1643 (cross-tenant isolation hardening, Goal #221). The KV-v2 handlers in
:mod:`meho_backplane.connectors.vault.ops` forward the agent-supplied
``mount`` / ``path`` to hvac **verbatim**. The intended access boundary is
the Vault ``meho-mcp`` role's ACL policy (per-operator templating,
``docs/cross-repo/connector-vault-policy.md`` §2). If that policy is
mis-provisioned *too broadly* — e.g. the templated identity segment is
dropped, or a wildcard leaks into the rendered output — a tenant-A caller
could read ``tenant-b/...`` secrets. This module adds a **defense-in-depth**
check *in front of* the hvac call so a broken Vault policy is not the only
thing standing between two tenants.

It is deliberately *additive*: the Vault policy stays the primary gate
(this guard never grants access the policy denies — it only ever denies
earlier). See ``docs/codebase/connectors-vault-tenant-scope.md`` for the
namespace convention, the rationale, and the failure mode.

Default-on as of #1725
----------------------
The canonical KV layout is now per-tenant
(``secret/data/tenants/<tenant_id>/<target>``, #1723), so the guard ships
**enforcing** by default. The guard is controlled by
:attr:`~meho_backplane.settings.Settings.vault_kv_tenant_scope_prefix`:

* **the mount-pinned default** ``"secret/tenants/{tenant_id}/"`` → the
  requested logical path must begin with the rendered prefix, or
  :class:`VaultTenantScopeError` is raised before any Vault round-trip. The
  mount segment is part of the default because the match candidate is the
  normalised ``<mount>/<path>`` (see :func:`_normalised_logical_path`) and
  the KV-v2 handlers default ``mount="secret"`` — a *path-only*
  ``"tenants/{tenant_id}/"`` would render to ``tenants/<id>/`` and never
  match the ``secret/tenants/<id>/...`` candidate, denying every legitimate
  per-tenant call.
* **empty** (``VAULT_KV_TENANT_SCOPE_PREFIX=""``) → the tenant prefix check
  is off for a tenant without an entry in ``VAULT_OIDC_ROLE_BY_TENANT``, and
  any plain path passes for it. A tenant with an entry (its own Vault login
  role) always gets the check, with the folder ``secret/tenants/{tenant_id}/``
  (:func:`effective_tenant_scope_template`). A path with a ``.`` / ``..``
  segment, a ``%`` or a backslash is refused for every tenant
  (:func:`is_plain_kv_path`): that rule does not depend on a prefix. A
  deploy still mid-migration (secrets under the retired per-``sub`` layout)
  opts out this way, for its tenants without a role entry, until its
  secrets are relocated.

The system/shim operator (Nil-UUID tenant, empty ``raw_jwt``) is exempt:
its only callers exercise the unauthenticated ``vault.sys.health`` op and
forward no token to Vault, so there is no tenant identity to bind against.

A small set of **platform paths** is also exempt — but only for
**read-only** ops — fixed, shared, non-tenant secrets the platform itself
reads under any authenticated operator's identity. The only such path
today is the federation-proof health-check secret
(``secret/meho/test/federation``, read by ``GET /api/v1/health`` to prove
the JWT→OIDC→Vault chain). It is provisioned shared per the Goal #11
cross-repo contract and carries no tenant data, so the per-tenant guard
must not deny that read once enforced by default (#1725). The exemption is
deliberately a closed allow-list, not a pattern, so it cannot be widened
by a caller-supplied path; and it is scoped to read-only verbs
(``vault.kv.read`` / ``vault.kv.list`` / ``vault.kv.versions``) so a
``put`` / ``patch`` / ``delete`` to the shared platform path under a
non-owning operator is still tenant-scoped (#1725 M1) — the health route
only ever reads it.
"""

from __future__ import annotations

from uuid import UUID

from meho_backplane.auth.operator import Operator
from meho_backplane.auth.vault import _resolve_role_for_tenant
from meho_backplane.connectors._shared.vault_creds import TargetSecretForbiddenError
from meho_backplane.settings import get_settings

__all__ = [
    "PLATFORM_EXEMPT_PATHS",
    "REASON_OUTSIDE_TENANT",
    "REASON_PATH_COULD_MOVE",
    "REASON_SHARED_PLATFORM_PATH",
    "TargetSecretTenantScopeError",
    "VaultTenantScopeError",
    "count_tenants_with_own_vault_role",
    "effective_tenant_scope_template",
    "effective_tenant_scope_template_for_tenant",
    "enforce_tenant_scope",
    "is_plain_kv_path",
    "outside_tenant_folder_reason",
    "rendered_tenant_prefix",
    "tenant_has_own_vault_role",
]

#: The Nil UUID the vault-connector shim synthesises as the system
#: operator's ``tenant_id`` (mirrors
#: :data:`meho_backplane.connectors.vault.connector._SYSTEM_TENANT_ID`).
#: A caller carrying this tenant has no real tenant identity, so the guard
#: is skipped for it. Duplicated here rather than imported to avoid a
#: connector ↔ ops import cycle; a regression test pins the two equal.
_SYSTEM_TENANT_ID: UUID = UUID(int=0)

#: Closed allow-list of normalised ``<mount>/<path>`` candidates the guard
#: never denies, regardless of operator tenant. These are fixed, shared,
#: non-tenant platform secrets the backplane reads on its own behalf under
#: the request operator's identity (the audit trail keeps the real
#: operator). Currently only the federation-proof health secret
#: ``GET /api/v1/health`` reads. Kept as an explicit set — never a prefix or
#: glob — so a caller cannot smuggle a tenant escape through it. A
#: regression test pins this equal to the health route's
#: ``_FEDERATION_PROOF_PATH`` rendered onto the default ``secret`` mount.
#:
#: This guard is Vault-specific: it only runs on the ``vault.kv.*`` op path.
#: The #2231 backend-agnostic federation proof reads a non-Vault backend's
#: probe secret (``gsm:<project>/<probe-secret>``) through the
#: credential-backend seam, which never traverses this guard — the GSM
#: backend reads under MEHO's own deployment identity, not a per-operator
#: tenant scope, so its probe secret is reachable without an entry here.
PLATFORM_EXEMPT_PATHS: frozenset[str] = frozenset({"secret/meho/test/federation"})

#: Path segments the guard refuses. ``.`` and ``..`` would let a path that
#: starts with the tenant prefix point somewhere else once the HTTP client
#: or Vault resolves them.
_REFUSED_SEGMENTS: frozenset[str] = frozenset({".", ".."})

#: Characters the guard refuses anywhere in the path. ``%`` starts a
#: URL-encoded character (``%2e%2e`` is ``..``, ``%2f`` is ``/``), and a
#: backslash can act as a path separator. A KV path never needs either.
_REFUSED_CHARACTERS: frozenset[str] = frozenset({"%", "\\"})

#: The reasons :class:`VaultTenantScopeError` carries. None names
#: the path, so a caller that must not echo the path can still say why.
REASON_PATH_COULD_MOVE = "the path has a '.' or '..' segment, a '%' or a backslash, or '//'"
REASON_OUTSIDE_TENANT = "the path is outside the caller's tenant"
REASON_SHARED_PLATFORM_PATH = "the path is a shared platform secret that parameters may not name"


class VaultTenantScopeError(Exception):
    """A ``vault.kv.*`` call requested a path the operator may not name.

    Raised by :func:`enforce_tenant_scope` **before** the hvac call when
    the requested logical path has a ``.`` / ``..`` segment, a ``%`` or a
    backslash (with any prefix setting), or when
    :attr:`~meho_backplane.settings.Settings.vault_kv_tenant_scope_prefix`
    is configured and the path does not begin with the operator's rendered
    tenant prefix. :attr:`reason` says which, without the path
    (:data:`REASON_PATH_COULD_MOVE` or :data:`REASON_OUTSIDE_TENANT`). The
    dispatcher's ``connector_error``
    branch wraps the raised exception into a structured
    :class:`~meho_backplane.connectors.schemas.OperationResult` with
    ``extras["exception_class"] == "VaultTenantScopeError"`` — distinct
    from the ``VaultClientError`` family (login-phase) and from generic
    read-phase errors, so a caller can tell a *local policy denial* apart
    from a Vault-side 403.

    The message names the rendered prefix but **never** echoes secret
    material — only the (non-secret) mount/path the caller already supplied.
    """

    def __init__(self, message: str, *, reason: str = REASON_OUTSIDE_TENANT) -> None:
        super().__init__(message)
        if not hasattr(self, "reason"):
            self.reason = reason


class TargetSecretTenantScopeError(TargetSecretForbiddenError, VaultTenantScopeError):
    """MEHO's own tenant folder check refused a target's ``secret_ref`` before Vault was asked.

    Subclasses both :class:`TargetSecretForbiddenError` (so dispatch and
    target probes return ``connector_vault_forbidden`` with MEHO's tenant-check
    wording) and :class:`VaultTenantScopeError` (so callers catching the
    tenant-scope error directly keep working).
    """

    def __init__(
        self,
        *,
        target_name: str,
        secret_ref: str,
        reason: str,
        check_runner: bool = False,
    ) -> None:
        self.reason = reason
        TargetSecretForbiddenError.__init__(
            self,
            target_name=target_name,
            secret_ref=secret_ref,
            refused_by="tenant_scope",
            check_runner=check_runner,
        )


#: The folder template a tenant with its own Vault login role gets when the
#: install-wide ``VAULT_KV_TENANT_SCOPE_PREFIX`` is empty.
DEFAULT_TENANT_SCOPE_TEMPLATE = "secret/tenants/{tenant_id}/"


def tenant_has_own_vault_role(operator: Operator) -> bool:
    """Whether *operator*'s tenant has an entry in ``VAULT_OIDC_ROLE_BY_TENANT``."""
    return _tenant_id_has_own_vault_role(operator.tenant_id)


def _tenant_id_has_own_vault_role(tenant_id: UUID) -> bool:
    return _resolve_role_for_tenant(get_settings().vault_oidc_role_by_tenant, tenant_id) is not None


def count_tenants_with_own_vault_role(overrides_csv: str) -> int:
    """Count the tenants in *overrides_csv* (the ``VAULT_OIDC_ROLE_BY_TENANT`` value).

    A tenant listed twice counts once. An entry the role lookup skips (no
    ``=``, no role, no UUID) does not count.
    """
    tenants: set[UUID] = set()
    for entry in overrides_csv.split(","):
        key, sep, role = entry.partition("=")
        if not sep or not role.strip():
            continue
        try:
            tenants.add(UUID(key.strip()))
        except ValueError:
            continue
    return len(tenants)


def effective_tenant_scope_template(operator: Operator) -> str:
    """Return the folder template that applies to *operator*; ``""`` means no folder check.

    * ``VAULT_KV_TENANT_SCOPE_PREFIX`` when it is not empty;
    * else ``secret/tenants/{tenant_id}/`` when the operator's tenant has its
      own Vault login role;
    * else empty.
    """
    return effective_tenant_scope_template_for_tenant(operator.tenant_id)


def effective_tenant_scope_template_for_tenant(tenant_id: UUID) -> str:
    """Return the folder template for the tenant *tenant_id*; ``""`` means no folder check."""
    template = get_settings().vault_kv_tenant_scope_prefix.strip()
    if template:
        return template
    if _tenant_id_has_own_vault_role(tenant_id):
        return DEFAULT_TENANT_SCOPE_TEMPLATE
    return ""


def rendered_tenant_prefix(operator: Operator, *, template: str) -> str:
    """Render the per-tenant logical-path prefix for *operator*.

    *template* is a ``str.format`` string carrying a single ``{tenant_id}``
    placeholder (validated non-empty by the caller). The operator's
    ``tenant_id`` UUID is rendered in its canonical dashed lowercase form
    (``str(UUID)``), matching how tenant UUIDs appear everywhere else in
    the codebase (audit rows, JWT claims).
    """
    return template.format(tenant_id=operator.tenant_id)


def _normalised_logical_path(mount: str, path: str) -> str:
    """Build the ``<mount>/<path>`` string the guard matches the prefix against.

    The KV handlers split the address into hvac's ``(mount_point, path)``
    pair; we recombine them into one logical string so a tenant prefix can
    constrain either the mount segment or the path segment (a deploy may
    partition tenants by mount *or* by a path prefix). Leading/trailing
    slashes are normalised away so ``"tenant-x/"`` matches ``"tenant-x/a"``
    regardless of stray slashes the caller typed.
    """
    clean_mount = mount.strip().strip("/")
    clean_path = path.strip().strip("/")
    return f"{clean_mount}/{clean_path}"


def is_plain_kv_path(candidate: str) -> bool:
    """Return ``True`` when *candidate* has no segment or character that could move it.

    Refuses a ``.`` or ``..`` segment, a repeated ``//`` (which hvac
    collapses before sending to Vault), and any character in
    :data:`_REFUSED_CHARACTERS`. Without this, ``tenants/<own>/../<other>/x``
    starts with the caller's prefix but reads another tenant's path once the
    HTTP client resolves the dot segments, and ``meho//test/federation``
    would bypass exact shared-platform checks before hvac collapses it.
    """
    if any(char in candidate for char in _REFUSED_CHARACTERS):
        return False
    if "//" in candidate:
        return False
    return not any(segment in _REFUSED_SEGMENTS for segment in candidate.split("/"))


def outside_tenant_folder_reason(
    tenant_id: UUID,
    *,
    mount: str,
    path: str,
    read_only: bool = True,
    allow_platform_exempt: bool = True,
) -> str | None:
    """Say why a store path is outside the tenant's folder, or ``None`` when it is not.

    Never raises. It uses the same rules as :func:`enforce_tenant_scope`: the
    same path joining, the same segment border and, for reads when
    *allow_platform_exempt* is true, the same :data:`PLATFORM_EXEMPT_PATHS`.
    When the folder check is off for the tenant
    (:func:`effective_tenant_scope_template_for_tenant` is empty) or
    the tenant is the system shim, the answer is ``None`` unless
    *allow_platform_exempt* is false and the path is a shared platform path.

    The answer is :data:`REASON_PATH_COULD_MOVE`,
    :data:`REASON_SHARED_PLATFORM_PATH`, or :data:`REASON_OUTSIDE_TENANT`.
    """
    candidate = _normalised_logical_path(mount, path)
    if not is_plain_kv_path(candidate):
        return REASON_PATH_COULD_MOVE
    if not allow_platform_exempt and candidate in PLATFORM_EXEMPT_PATHS:
        return REASON_SHARED_PLATFORM_PATH
    template = effective_tenant_scope_template_for_tenant(tenant_id)
    if not template or tenant_id == _SYSTEM_TENANT_ID:
        return None
    if read_only and allow_platform_exempt and candidate in PLATFORM_EXEMPT_PATHS:
        return None
    normalised_prefix = template.format(tenant_id=tenant_id).strip().strip("/")
    if candidate == normalised_prefix or candidate.startswith(normalised_prefix + "/"):
        return None
    return REASON_OUTSIDE_TENANT


def enforce_tenant_scope(
    operator: Operator,
    *,
    mount: str,
    path: str,
    read_only: bool,
    allow_platform_exempt: bool = True,
) -> None:
    """Deny a ``vault.kv.*`` call whose path escapes the operator's tenant namespace.

    Two rules, in this order:

    1. The normalised ``<mount>/<path>`` must be plain: no ``.`` / ``..``
       segment, no ``%`` (a URL-encoded character) and no backslash. This
       rule runs for every caller and with any prefix setting, also when the
       prefix is empty.
    2. The path must begin with the operator's rendered tenant prefix.
       Enforced by default
       (``vault_kv_tenant_scope_prefix="secret/tenants/{tenant_id}/"``).
       Skipped only when the prefix is explicitly emptied
       (``VAULT_KV_TENANT_SCOPE_PREFIX=""``) and the operator's tenant has
       no entry in ``VAULT_OIDC_ROLE_BY_TENANT`` (a tenant with its own
       Vault login role gets ``secret/tenants/{tenant_id}/``), when *operator* is the
       Nil-tenant system shim, or — for **read-only** ops only — when the
       path is one of the fixed :data:`PLATFORM_EXEMPT_PATHS` (shared
       non-tenant platform secrets, e.g. the federation-proof health read).

    Raises :class:`VaultTenantScopeError` when either rule fails.

    Parameters
    ----------
    operator
        The request-scoped operator. ``operator.tenant_id`` supplies the
        binding identity; it is already populated on every authenticated
        handler call (the dispatcher threads the real
        :class:`~meho_backplane.auth.operator.Operator`).
    mount, path
        The mount handle and logical path the handler is about to forward
        to hvac, already ``.strip()``-ed by the handler.
    read_only
        Whether the calling op only reads/lists (``vault.kv.read`` /
        ``vault.kv.list`` / ``vault.kv.versions``) or mutates
        (``vault.kv.put`` / ``vault.kv.patch`` / ``vault.kv.delete`` /
        ``vault.kv.metadata.delete``). The
        :data:`PLATFORM_EXEMPT_PATHS` allow-list is honoured **only** for
        read-only ops: the sole exempt path is the federation-proof health
        secret which the health route only ever reads, so a write/delete to
        it under a non-owning operator must still be tenant-scoped (#1725
        M1). Required (no default) so every callsite makes its verb class
        explicit rather than silently inheriting an exemption.

    Raises
    ------
    VaultTenantScopeError
        The requested path could move, or falls outside the operator's
        tenant prefix.
    """
    candidate = _normalised_logical_path(mount, path)
    if not is_plain_kv_path(candidate):
        # Refused with any prefix setting: the HTTP client or Vault could
        # resolve or collapse such a path to a place the caller did not name.
        raise VaultTenantScopeError(
            f"vault.kv request refused: requested {candidate!r} has a '.' or '..' "
            f"segment, a '%' or a backslash, or '//' (tenant_id={operator.tenant_id})",
            reason=REASON_PATH_COULD_MOVE,
        )

    if not allow_platform_exempt and candidate in PLATFORM_EXEMPT_PATHS:
        raise VaultTenantScopeError(
            "vault.kv request refused: parameter secret reference cannot name shared "
            f"platform path {candidate!r} (tenant_id={operator.tenant_id})",
            reason=REASON_SHARED_PLATFORM_PATH,
        )

    template = effective_tenant_scope_template(operator)
    if not template:
        # No folder check for this caller; only the plain-path and shared-platform rules apply.
        return
    if operator.tenant_id == _SYSTEM_TENANT_ID:
        # System/shim operator: no real tenant to bind against; its only
        # callers run the unauthenticated sys.health op.
        return

    if read_only and allow_platform_exempt and candidate in PLATFORM_EXEMPT_PATHS:
        # A fixed, shared, non-tenant platform secret (e.g. the
        # federation-proof health read) — exempt by closed allow-list so
        # default-on enforcement does not deny the platform's own probes.
        # Scoped to read-only ops: the health route only reads this path,
        # so a put/patch/delete to it stays tenant-scoped (#1725 M1).
        return

    prefix = rendered_tenant_prefix(operator, template=template)
    normalised_prefix = prefix.strip().strip("/")

    # Match on a path-segment boundary so a "tenant-1" prefix cannot be
    # satisfied by a "tenant-12/..." path. The candidate is normalised to
    # "<mount>/<path>"; an in-namespace request is the prefix itself or the
    # prefix followed by "/".
    if candidate == normalised_prefix or candidate.startswith(normalised_prefix + "/"):
        return

    raise VaultTenantScopeError(
        "vault.kv request outside tenant namespace: "
        f"requested {candidate!r} is not within tenant prefix "
        f"{normalised_prefix!r} (tenant_id={operator.tenant_id})",
        reason=REASON_OUTSIDE_TENANT,
    )
