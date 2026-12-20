# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Abstract base class for all MEHO connectors.

Every connector implementation (VaultConnector, HttpConnector, etc.) inherits
from :class:`Connector` and provides the two abstract async methods
(``fingerprint`` and ``probe``). ``execute`` has a default that refuses a
direct call: operations run through the dispatcher. The ``Target``
placeholder is replaced with a concrete import in T5 once G0.3 lands the
Target model.
"""

from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import Any, Literal

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.schemas import (
    CandidateHint,
    FingerprintResult,
    OperationResult,
    ProbeResult,
    TopologyHints,
)
from meho_backplane.connectors.target_form import CredentialWay, TargetField
from meho_backplane.own_message import ConnectorOwnMessage

__all__ = [
    "Connector",
    "ConnectorInvalidParamsError",
    "ConnectorOwnMessage",
    "ConnectorPathNotAllowedError",
    "ConnectorResourceNotFoundError",
    "ConnectorUpstreamError",
    "ShimKind",
    "shim_kind",
]

# Forward declaration — replaced with `from meho_backplane.targets import Target`
# in G0.2-T5 once G0.3 lands the Target model.
type Target = Any


class ConnectorResourceNotFoundError(Exception):
    """A connector identified an addressed upstream resource as absent.

    Connectors raise this only for an explicit upstream missing-resource
    signal, never by inferring absence from a transport failure.  The
    dispatcher turns it into the common structured ``not_found`` envelope,
    keeping vendor fault parsing at the connector boundary.
    """

    def __init__(self, resource_ids: list[str], message: str) -> None:
        super().__init__(message)
        self.resource_ids = resource_ids


class ConnectorInvalidParamsError(Exception):
    """The handler refuses the call because its input does not fit.

    Raise it only before the call changed anything: nothing was done. A
    read the handler made to find this out (for example of a config) is fine.
    ``str(exc)`` is the sentence for the caller: what does not fit and what
    to send instead. Write it yourself; never put a secret or the vendor's
    text in it. *param* names the parameter at fault, when there is one.
    The dispatcher answers ``invalid_params`` with this sentence, the same
    error code as a call that the params check refuses.
    """

    param: str | None = None

    def __init__(self, message: str, *, param: str | None = None) -> None:
        super().__init__(message)
        self.param = param


class ConnectorPathNotAllowedError(ValueError, ConnectorOwnMessage):
    """A path of the call is outside the folders the operation may use.

    The connector raises it before it sends anything to the target. The
    dispatcher answers ``status="error"`` with
    ``extras.error_code="path_not_allowed"`` and the list of folders in
    ``extras.allowed_folders``, and the audit row records status 400. The
    message is MEHO's own sentence and holds no value of the call.
    """

    def __init__(self, message: str, *, allowed_folders: tuple[str, ...]) -> None:
        super().__init__(message)
        self.allowed_folders = allowed_folders


class ConnectorUpstreamError(Exception):
    """The upstream API answered a call with a non-success HTTP status.

    For connectors whose client library does not raise
    :exc:`httpx.HTTPStatusError`. The connector reads the status and the
    upstream's own error message at its boundary and raises this (or a
    subclass). The dispatcher's ``connector_error`` envelope then carries
    ``extras.http_status`` and ``extras.upstream_message``, the same keys
    the ``httpx`` path sets, so the caller sees the status code and the
    upstream's message instead of a bare exception class.
    """

    def __init__(self, message: str, *, http_status: int, upstream_message: str | None) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.upstream_message = upstream_message


#: G0.28-T1 (#1967) — tri-state dispatchability classification of a
#: connector class, replacing the binary ``issubclass(GenericRestConnector)``
#: predicate that the resolver, dispatcher, ingest-registration, and
#: delete-connector sites used as a "this is a dead shim" discriminator.
#:
#: * ``"none"`` — a hand-coded connector (the default for every
#:   :class:`Connector` subclass): a bespoke per-product class. Fully
#:   dispatchable; the resolver's most-dispatchable tier.
#: * ``"profiled"`` — a
#:   :class:`~meho_backplane.connectors.profiled.ProfiledRestConnector`:
#:   an ingested REST connector made dispatchable by a reviewed declarative
#:   ``ExecutionProfile`` (G0.28 Initiative #1965). Dispatchable, but loses
#:   the resolver tie-break to a more-specific hand-coded class so a vetted
#:   profile cannot shadow a bespoke connector (the #1750/#1798 footgun).
#: * ``"bare"`` — a
#:   :class:`~meho_backplane.operations.ingest.connector_registration.GenericRestConnector`
#:   auto-shim: scaffolded on first ingest so a spec resolves before any
#:   per-product class exists, but non-dispatchable (its ``auth_headers`` /
#:   ``execute`` raise :class:`NotImplementedError`). The resolver demotes
#:   it whenever any dispatchable candidate is present.
ShimKind = Literal["bare", "profiled", "none"]


class Connector(ABC):
    """Abstract base for all MEHO connectors.

    Subclasses advertise themselves through five class-level attributes that
    the G0.6 registry v2 (#393) keys on:

    * :attr:`product` — product slug, e.g. ``"vsphere"``, ``"vault"``,
      ``"bind9"``.
    * :attr:`version` — connector implementation version
      (e.g. ``"2.x"`` for a Harbor 2.x connector). Empty string means
      "unversioned" and preserves v1 single-product registry behaviour.
    * :attr:`impl_id` — implementation discriminator, e.g.
      ``"bind9-ssh"`` vs ``"bind9-rndc"``. Empty string preserves
      v1 behaviour.
    * :attr:`supported_version_range` — PEP 440-style version spec
      (e.g. ``">=8.5,<10.0"``) the connector advertises against a
      target's fingerprinted product version. ``None`` means "any
      version" and preserves v1 behaviour. A class that leaves it
      ``None`` also sets :attr:`version_range_reason`.
    * :attr:`priority` — integer tie-break for the registry v2 resolver
      (#393) when two connectors match the same ``(product, version)``;
      higher wins.

    The defaults on the four new attributes are chosen so existing v1
    subclasses (VaultConnector — #244; KubernetesConnector skeleton —
    #321) keep working without modification. Two required async methods
    (:meth:`fingerprint` and :meth:`probe`) cover the v0.2 surface;
    :meth:`execute` has a default that refuses a direct call.
    """

    # Set on subclass: "vsphere", "vault", "bind9", etc.
    product: str

    # G0.6-T3 (#394) — registry v2 metadata. Defaults preserve v1 behaviour.
    version: str = ""
    impl_id: str = ""
    supported_version_range: str | None = None
    priority: int = 0

    #: Why ``supported_version_range`` is ``None``, in one plain sentence
    #: (for example "Microsoft Graph is called at API version 1.0"). A
    #: connector class that leaves the range ``None`` must set this, or the
    #: check in ``backend/tests/test_connector_version_ranges.py`` fails.
    #: The generated connector page shows it in the "Built for" column.
    #: Setting it means "any product version is fine, on purpose".
    version_range_reason: str | None = None

    #: Whether the fallback registration ``(product, "", "")`` of this class
    #: also checks :attr:`supported_version_range`. ``False`` (the default):
    #: the fallback serves a target of any version. ``True``: the fallback
    #: still serves a target whose version is unknown, but the resolver
    #: does not pick the class for a target whose known version is outside
    #: the range, and its error names the range. A probe skips this check,
    #: so a target can be probed again after its system is upgraded.
    strict_version_range: bool = False

    #: The products a probe must report for this class to serve a target
    #: (the ``product`` of the target's fingerprint). ``None`` (the
    #: default): any product, and a target that was never probed. When set,
    #: the resolver picks the class only for a probed target whose product
    #: is in the set. Use it when two products share one product slug and
    #: overlapping version numbers, so the version range alone cannot tell
    #: them apart.
    fingerprint_products: frozenset[str] | None = None

    #: One plain sentence on what the connector does, shown in the
    #: "What it does" column of the generated connector list on the docs
    #: site. ``None`` (the default) leaves the column empty for this row.
    summary: str | None = None

    #: Other names people and models use for :attr:`product`, for example
    #: ``("vcenter", "vsphere")`` for a VMware connector. With the switch
    #: ``CONNECTOR_LIST_PRODUCT_ALIASES`` on, a ``product`` filter of
    #: ``meho_connector_list`` also matches these names (case is ignored).
    #: The connector declares them; the core only reads them.
    product_aliases: tuple[str, ...] = ()

    #: The port a target of this product usually has, or ``None`` (not
    #: declared). The connector declares it; the core only reads it.
    default_port: int | None = None

    #: The extra settings a target of this connector needs (keys in the
    #: target's ``extras``). ``None`` (the default) means not declared. See
    #: :mod:`meho_backplane.connectors.target_form`.
    target_fields: tuple[TargetField, ...] | None = None

    #: The ways to log in, each with the fields of the secret. ``None`` (the
    #: default) means not declared; an empty tuple means "declared: no
    #: credential needed". Two or more ways are for a connector with a choice,
    #: for example a key or a password.
    credential_ways: tuple[CredentialWay, ...] | None = None

    #: The op id of one ``safe`` read of this connector that needs no input
    #: beyond the target. It proves that the address, the login and the
    #: rights work. ``None`` (the default) means not declared. MEHO checks it
    #: at start.
    test_operation: str | None = None

    # G0.28-T1 (#1967) — tri-state dispatchability classification. The
    # default ``"none"`` marks every connector a hand-coded class unless it
    # explicitly opts into a shim tier: ``GenericRestConnector`` sets
    # ``"bare"`` and ``ProfiledRestConnector`` sets ``"profiled"``. Read via
    # the module-level :func:`shim_kind` helper, never ``issubclass``. See
    # :data:`ShimKind`.
    _shim_kind: ShimKind = "none"

    #: Opt-in for a connector-owned check that compares an ingested catalog
    #: descriptor with a resolved target before dispatch policy runs. The
    #: default keeps existing connectors and descriptor kinds unchanged.
    enforces_catalog_target_compatibility: bool = False

    #: Opt-in flag for newer topology populators gated behind the
    #: ``TOPOLOGY_ESTATE_GRAPH`` switch (off by default). When ``True`` and
    #: the switch is off, ``refresh_target_topology`` treats the connector
    #: as having no populator so no new nodes are written while off.
    topology_requires_estate_graph_switch: bool = False

    #: Whether operations ingested from an API file may run on this class.
    #: An ingested operation sends the method and path of its file with the
    #: connector's login, and runs none of the checks a hand-written
    #: operation of the class runs. So the default is ``False``: the
    #: dispatcher refuses such an operation with ``ingested_ops_not_accepted``
    #: and the ingest pipeline refuses a file under the name of such a class.
    #: The generic and profiled classes, and the hand-written classes built
    #: to serve an ingested catalog, set it to ``True``.
    accepts_ingested_operations: bool = False

    #: PEP 440 version spec (for example ``">=8.0,<9.0"``) of the target
    #: versions every composite (multi-step) operation of this connector's
    #: catalog works on. A composite runs its steps itself, so the catalog
    #: check above never sees them. When this is set, the dispatcher refuses
    #: a composite of this catalog with ``unqualified_target_version`` before
    #: it runs, if the target's version is unknown or outside the range.
    #: ``None`` (the default) means no check. The connector author owns the
    #: range: it must hold for every step of every composite of the catalog.
    composite_supported_version_range: str | None = None

    @classmethod
    def catalog_target_incompatibility(
        cls,
        *,
        descriptor_source_kind: str,
        target_product: str | None,
        target_version: str | None,
        selected_target_connector: type["Connector"] | None,
    ) -> str | None:
        """Return an operator-safe reason when a catalog cannot serve a target.

        The dispatcher supplies only descriptor source metadata and pure
        target-resolution facts. Connector packages own any vendor-specific
        predicate; returning ``None`` permits normal policy and execution.
        """
        del cls, descriptor_source_kind, target_product, target_version, selected_target_connector
        return None

    @abstractmethod
    async def fingerprint(
        self,
        target: Target,
        operator: Operator | None = None,
    ) -> FingerprintResult:
        """Return the canonical fingerprint shape.

        ``operator`` (optional) is the request-scoped operator. When the
        fingerprint path needs to read per-target vendor credentials from
        Vault (the K8s surface, and any future
        connector that authenticates a session against the fingerprint
        endpoint), the operator's validated Keycloak ``raw_jwt`` flows to
        Vault's JWT/OIDC auth method via
        :func:`~meho_backplane.auth.vault.vault_client_for_operator` —
        the same code path the dispatch surface uses. The probe route
        passes the real route operator; background callers (readiness
        probe, K8s topology refresh) pass ``None`` and the implementation
        falls back to
        :func:`~meho_backplane.connectors._shared.system_operator.synthesise_system_operator`
        which fails closed at the live Vault round-trip (its placeholder
        JWT is deliberately not a valid Keycloak token).

        G0.16-T4 (#1306) widened this signature to converge the probe
        route's Vault credential read with the dispatch path's (the
        ``vault OIDC malformed jwt: must have three parts`` error the
        v0.8.0 dogfood surfaced was the placeholder JWT reaching the
        live Vault loader on the probe route while dispatch passed a
        real operator's JWT). Connectors whose fingerprint does not
        touch Vault (bind9 over SSH, holodeck, the docs surface) accept
        the parameter and ignore it — the widened signature is a
        single-source convergence point, not a behaviour change for
        those connectors.
        """

    @abstractmethod
    async def probe(self, target: Target) -> ProbeResult:
        """Lightweight reachability + auth-challenge check."""

    async def execute(
        self,
        target: Target,
        op_id: str,
        params: dict[str, Any],
    ) -> OperationResult:
        """Refuse a direct call: an operation runs only as a registered operation.

        MEHO never calls this method. The dispatcher runs the handler that
        :func:`~meho_backplane.operations.typed_register.register_typed_operation`
        recorded for the operation (or, for an operation from an API file,
        its ``EndpointDescriptor`` row). So a connector, and a connector
        package, does not write its own ``execute``.
        """
        del target, params
        raise NotImplementedError(
            f"{type(self).__name__}.execute is not a way to run {op_id!r}. "
            "Register the operation with register_typed_operation and run it "
            "through MEHO: call_operation, or `meho operation call`."
        )

    # G9.1-T2 (#449) — topology discovery hooks. Default no-op implementations
    # keep every shipped subclass compilable without modification; per-product
    # overrides land in G3.x Initiative tasks (vSphere, Kubernetes, Vault).
    async def discover_topology(self, target: Target) -> TopologyHints:
        """Return the topology snapshot for ``target``.

        The G9.1-T3 refresh service calls this method on demand and on a
        scheduled cadence; the returned :class:`TopologyHints` is diffed
        against existing ``graph_node`` + ``graph_edge`` rows for the
        same ``(tenant_id, target_id)`` and applied as inserts /
        updates / soft-deletes.

        The base-class default returns an empty :class:`TopologyHints`
        with ``discovered_at`` stamped at call time. Connectors that
        can derive nodes + edges from a probe (vSphere, Kubernetes,
        Vault — per Initiative #363) override this method; connectors
        with nothing to contribute inherit the no-op default.
        """
        return TopologyHints(discovered_at=datetime.now(UTC))

    async def list_candidates(
        self,
        seed_target: Target | None = None,
        operator: Operator | None = None,
    ) -> list[CandidateHint]:
        """Return potentially-reachable targets the connector inferred.

        The G9.1-T6 ``meho targets discover`` CLI verb surfaces these
        candidates to the operator; ``seed_target`` is optional and lets
        a connector scope the discovery to one known target's reach
        (e.g. for Kubernetes, ``seed_target=cluster-1`` can surface peer
        clusters present in the same kubeconfig context tree).

        ``operator`` (optional) is the caller of the discover route. A
        connector that must read the seed's secret to ask its vendor
        (Azure lists the subscriptions the seed's login can see) reads it
        under this operator's identity, the same way :meth:`fingerprint`
        does.

        The base-class default returns ``[]``. Connectors that can list
        candidates (vSphere — ESXi hosts a vCenter sees but no target
        exists for; Kubernetes — peer cluster contexts) override.
        Auto-registration is out of scope (Initiative #363): the
        operator reviews returned candidates and runs ``meho targets
        create`` to register them.
        """
        return []


def shim_kind(connector: type[Connector] | Connector) -> ShimKind:
    """Return the tri-state dispatchability classification of *connector*.

    Reads the :attr:`Connector._shim_kind` class attribute off either a
    connector **class** (the resolver / ingest-registration / delete sites,
    which classify ``type[Connector]`` candidates) or a connector
    **instance** (the dispatcher, which classifies the live
    ``connector_instance`` it is about to call). The attribute is inherited,
    so the dynamically-synthesised ``AutoShim_*`` subclasses of
    :class:`~meho_backplane.operations.ingest.connector_registration.GenericRestConnector`
    report ``"bare"`` without setting it themselves.

    This is the single classification seam the G0.28 tri-state predicate
    (#1967) routes every former ``issubclass(GenericRestConnector)`` site
    through; see :data:`ShimKind` for the tier semantics.
    """
    return connector._shim_kind
