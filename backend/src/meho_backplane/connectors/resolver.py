# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Connector resolver — pick the best implementation for a target.

G0.6-T2 (#393). The dispatcher (G0.6-T5, #396) calls
:func:`resolve_connector` to map a :class:`~meho_backplane.db.models.Target`
to a concrete connector class given the connectors registered via
:func:`~meho_backplane.connectors.registry.register_connector_v2` (or the
shipped v1 entry point).

Resolution input
================

The resolver reads three attributes from ``target``:

* ``target.product`` — product slug (matches ``Connector.product``).
* ``target.fingerprint`` → ``version`` — version string from the most
  recent probe of this target (e.g. ``"9.0.2"``). In production
  ``target.fingerprint`` is a JSON **dict** (the probe route persists
  ``FingerprintResult.model_dump(mode="json")``); duck-typed test
  targets may instead expose an object with ``.version``. The resolver
  reads both shapes. Optional — when unknown, the resolver falls back
  to ``target.version`` (operator-asserted), then to v1-style entries
  (entries registered with ``version=""``).
* ``target.version`` — operator-asserted product version (G0.15-T6
  #1215). Editable via
  :class:`~meho_backplane.targets.schemas.TargetCreate` /
  :class:`~meho_backplane.targets.schemas.TargetUpdate` so a fresh
  target can carry an explicit version before the first probe.
  Consulted only when ``fingerprint.version`` is absent; the probed
  value is always the authoritative source when present.
* ``target.fingerprint`` → ``product`` — the product the last probe
  reported. Read only for a class that sets
  :attr:`~meho_backplane.connectors.base.Connector.fingerprint_products`:
  that class matches only a target whose probed product is in the set
  (OpenBao 2.x and HashiCorp Vault 2.x share the slug ``vault`` and the
  version numbers).

A third, optional attribute participates in the tie-break:

* ``target.preferred_impl_id`` — operator/tenant override pinning a
  specific implementation when multiple connectors advertise support
  for the target's ``(product, version)``. Per the G0.6 Initiative
  scope, this column is added to the Target model by the G0.3
  amendments (#224); the resolver tolerates its absence today by
  reading via ``getattr(..., None)``.

Tie-break ladder
================

When two or more connectors advertise support for a target's
``(product, version)``:

1. **Versioned beats wildcard.** Some products have a *wildcard*
   registry entry alongside a *versioned* entry. The K8s connector
   was the original case (Kubernetes registers both
   ``("k8s", "", "")`` from :func:`register_connector` and
   ``("k8s", "1.x", "k8s")`` from :func:`register_connector_v2` so
   ``get_connector("k8s")`` keeps working for the ``/probe`` route
   while ``connector_id="k8s-1.x"`` resolves through v2); G0.15-T6
   (#1215) fans the pattern out across every typed connector by
   adding a ``(product, "", "")`` sibling registration so a fresh
   target with no fingerprint and no operator-asserted version still
   resolves. The wildcard candidate matches its product regardless of
   the class's ``supported_version_range`` attribute -- the empty
   ``(version, impl_id)`` slot in the registry key *is* the wildcard
   signal (see :func:`_filter_candidates`). The one exception is a class
   with ``strict_version_range``: its wildcard does not match a known
   version outside its range (a probe skips that check). When the wildcard and ≥1
   versioned entries share a candidate slot, the wildcard is
   *demoted* (removed from the candidate list) before the rest of
   the ladder runs. The wildcard is conceptually "matches any
   version" and shouldn't compete with a connector that names a
   specific version triple.

1b. **A more-dispatchable connector tier beats a less-dispatchable one.**
   Candidates are classified by the tri-state
   :func:`~meho_backplane.connectors.base.shim_kind` ladder (G0.28-T1
   #1967): ``"none"`` (hand-coded) > ``"profiled"``
   (:class:`~meho_backplane.connectors.profiled.ProfiledRestConnector`) >
   ``"bare"`` (the ``GenericRestConnector`` auto-shim the spec-ingestion
   pipeline registers per ingested ``(product, version, impl_id)`` so a
   freshly ingested spec resolves before any per-product class exists).
   Only the highest tier present survives; every lower-tier candidate is
   dropped *before* the specificity step. This is load-bearing because both
   a bare shim's ``derive_supported_version_range(version)`` and a profiled
   connector's bounded range pin a range *narrower* than a hand-coded
   class's broad range, so without this rung the lower tier would win the
   most-specific-version-match step before ``priority`` is ever consulted —
   a stray probe ingest (or a vetted profile) shadowing a shipped connector
   for everyone on a shared registry (#1750/#1798). When only one tier is
   present (a single hand-coded class, or a genuine catalog-first staging
   connector still only a bare shim), this rung is a no-op and that
   candidate still resolves.

2. **Most-specific-version-match wins.** A connector with
   ``supported_version_range=">=9.0,<10.0"`` (span = 1.0 minor versions)
   beats ``">=6.5,<10.0"`` (span = 3.5 minor versions) for a target with
   ``version="9.0.2"``. Specificity is measured by the size of the
   bounded interval covered by the SpecifierSet — smaller = more
   specific. A bounded range (both lower and upper) is always more
   specific than a half-bounded one; a half-bounded range is more
   specific than an unbounded one (``None`` / no range).

3. **Operator/tenant preference.** When specificity ties, the
   ``target.preferred_impl_id`` (if set) selects the matching
   implementation. Operators set this on the Target row to break ties
   that the version-range ladder cannot resolve (e.g. two vendors
   both advertising the same range for the same product).

4. **Connector class priority.** When operator preference doesn't
   disambiguate (not set, or the preferred impl isn't a candidate),
   the integer :attr:`Connector.priority` class attribute breaks the
   tie — higher wins.

If after all the steps above two or more candidates remain, the
resolver raises :exc:`AmbiguousConnectorResolution` listing the
candidates so the operator can set ``preferred_impl_id`` to pick one.

Zero candidates → :exc:`NoMatchingConnector`.

Why ``packaging.specifiers``
============================

The :mod:`packaging` library ships PEP 440-compliant version + specifier
parsing — the same code paths pip + setuptools use. Reusing it means
``Connector.supported_version_range`` strings parse identically to
``Requires-Dist`` strings in any Python project metadata. The library
is already installed in the backplane via transitive dependencies
(``pip``, ``setuptools``); G0.6-T2 promotes it to a direct dependency
to make the binding visible in ``pyproject.toml``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from meho_backplane.connectors.base import Connector, shim_kind
from meho_backplane.connectors.registry import connectors_for_tenant

__all__ = [
    "AmbiguousConnectorResolution",
    "NoMatchingConnector",
    "ResolutionLabel",
    "connector_serves_target",
    "resolve_connector",
    "resolve_connector_or_label",
    "stale_openbao_probe_hint",
]

#: Labels surfaced by :func:`resolve_connector_or_label` so callers
#: (dispatcher, ``/probe`` route, and any future "did this target wire?"
#: surface) can branch on the resolver outcome without re-catching the
#: exception class. Mirrors the structured ``error_code`` taxonomy the
#: dispatcher writes onto ``OperationResult.extras``.
ResolutionLabel = str  # one of "no_connector" / "ambiguous_connector"

_log = structlog.get_logger(__name__)

# The leading release number of a version string, such as ``13.16`` in
# ``13.16 (Debian 13.16-1.pgdg120+1)``.
_LEADING_VERSION = re.compile(r"\s*v?(\d+(?:\.\d+)*)")


# N818: the Error-suffix naming convention is intentionally violated —
# the acceptance criteria on the parent task (#393) name these exceptions
# `NoMatchingConnector` and `AmbiguousConnectorResolution` verbatim; the
# names ship across the spec, the docs, and the operator-facing error
# messages and shouldn't drift.
class NoMatchingConnector(LookupError):  # noqa: N818
    """No registered connector advertises support for the target."""


class AmbiguousConnectorResolution(LookupError):  # noqa: N818
    """Multiple registered connectors remain after the full tie-break ladder.

    The exception carries a sorted list of ``(product, version, impl_id)``
    tuples in :attr:`candidates` so the operator can set
    ``target.preferred_impl_id`` to one of them.
    """

    def __init__(self, message: str, candidates: list[tuple[str, str, str]]) -> None:
        super().__init__(message)
        self.candidates = candidates


# ---------------------------------------------------------------------------
# Internal candidate record
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Candidate:
    """A v2 registry entry that matches a target's (product, version).

    Held by the resolver during ranking; never leaks to callers (callers
    get a :class:`Connector` class or one of the two LookupError
    subclasses).
    """

    product: str
    version: str
    impl_id: str
    cls: type[Connector]
    # Specificity score; lower = more specific. Computed from
    # supported_version_range. See _specificity_score for the ladder.
    specificity_score: tuple[int, float]


# Sentinel specificity scores. The tuple ordering makes "smaller is more
# specific" sort naturally: (rank, span) with rank 0 = both bounds, 1 =
# one bound, 2 = no bound / unparseable.
#
# - (0, span)  — bounded range; span is the (upper - lower) distance.
# - (1, 0.0)   — one bound only (>= or < without the other side).
# - (2, 0.0)   — no range advertised (``supported_version_range is None``)
#                or unparseable. Treated as "matches anything"; least
#                specific.
_SPECIFICITY_BOUNDED = 0
_SPECIFICITY_HALF_BOUNDED = 1
_SPECIFICITY_UNBOUNDED = 2


def _specificity_score(spec_str: str | None) -> tuple[int, float]:
    """Compute a (rank, span) specificity score for a SpecifierSet string.

    Smaller score = more specific:

    * ``">=9.0,<10.0"`` → ``(0, 1.0)`` — bounded; span = 1.0
    * ``">=6.5,<10.0"`` → ``(0, 3.5)`` — bounded; span = 3.5
    * ``">=9.0"``       → ``(1, 0.0)`` — half-bounded
    * ``None`` / ``""`` → ``(2, 0.0)`` — unbounded / unparseable

    Spans are computed from the ``release`` tuple of each bound parsed as
    a :class:`packaging.version.Version`. The release tuple is converted
    to a float by treating it as a major.minor-style decimal (joining
    the first two release components with ``.``). For semver-typed
    products this matches operator intuition: ``>=9.0,<10.0`` spans
    1.0 minor versions, ``>=6.5,<10.0`` spans 3.5. Non-semver products
    (e.g. ``"5.0.0"`` with a fourth release component) still produce a
    deterministic, monotonic float; only the relative ordering matters
    for tie-break.
    """
    if not spec_str:
        return (_SPECIFICITY_UNBOUNDED, 0.0)
    try:
        spec = SpecifierSet(spec_str)
    except InvalidSpecifier:
        # Treat unparseable as "matches anything" rather than raising —
        # the connector still advertises support (we got here because it
        # matched on product + the SpecifierSet contains call below
        # decided membership), and a tie-break shouldn't blow up on a
        # cosmetic typo. The structured log line at registration time is
        # the right place to surface the typo.
        return (_SPECIFICITY_UNBOUNDED, 0.0)

    lower = _extract_lower_bound(spec)
    upper = _extract_upper_bound(spec)

    if lower is not None and upper is not None:
        return (_SPECIFICITY_BOUNDED, _version_to_float(upper) - _version_to_float(lower))
    if lower is not None or upper is not None:
        return (_SPECIFICITY_HALF_BOUNDED, 0.0)
    return (_SPECIFICITY_UNBOUNDED, 0.0)


def _extract_lower_bound(spec: SpecifierSet) -> Version | None:
    """Pick the lower bound from a SpecifierSet (``>=`` or ``>`` operator)."""
    for s in spec:
        if s.operator in (">=", ">", "=="):
            try:
                return Version(s.version)
            except InvalidVersion:
                return None
    return None


def _extract_upper_bound(spec: SpecifierSet) -> Version | None:
    """Pick the upper bound from a SpecifierSet (``<=`` or ``<`` operator)."""
    for s in spec:
        if s.operator in ("<=", "<"):
            try:
                return Version(s.version)
            except InvalidVersion:
                return None
    return None


def _version_to_float(v: Version) -> float:
    """Convert a :class:`Version` to a decimal float for span arithmetic.

    Uses the first two ``release`` components as ``major.minor``. Trailing
    components are ignored — they don't affect the relative ordering
    needed for tie-break specificity scoring (only the magnitude of the
    difference matters, and the major+minor pair captures it for every
    versioning scheme observed in target products).
    """
    release = v.release
    if not release:
        return 0.0
    if len(release) == 1:
        return float(release[0])
    return float(release[0]) + float(release[1]) / 10.0


# ---------------------------------------------------------------------------
# Public resolver
# ---------------------------------------------------------------------------


def resolve_connector(target: Any, *, for_probe: bool = False) -> type[Connector]:
    """Resolve a :class:`Target` to the best registered connector class.

    Reads ``target.product`` and (when available)
    ``target.fingerprint.version`` to build the candidate list, then
    applies the tie-break ladder documented in the module docstring.

    Returns the connector **class** — the dispatcher instantiates it.
    Tests can supply a duck-typed target with ``.product`` and a
    ``.fingerprint`` exposing ``.version`` (or ``None``).

    ``for_probe=True`` is for a call that only detects the target's product
    and version. It skips the range check of a class with
    :attr:`~meho_backplane.connectors.base.Connector.strict_version_range`,
    so a target can be probed again after its system was upgraded.

    Raises
    ------
    NoMatchingConnector
        Zero candidates after filtering.
    AmbiguousConnectorResolution
        Two or more candidates remain after the full tie-break ladder.
    """
    product = getattr(target, "product", None)
    if not isinstance(product, str) or not product:
        raise NoMatchingConnector(
            f"target has no product slug; cannot resolve a connector: target={target!r}"
        )

    target_version = resolve_target_version(target)
    preferred_impl_id = getattr(target, "preferred_impl_id", None)

    tenant_id = _target_tenant(target)
    candidates = _filter_candidates(
        product,
        target_version,
        tenant_id,
        strict=not for_probe,
        probed_product=_probed_product(target),
    )

    if not candidates:
        raise NoMatchingConnector(
            f"no connector advertises support for (product={product!r}, version={target_version!r})"
            + _supported_ranges_hint(product, tenant_id)
        )

    winner, reason, remaining = _run_tie_break_ladder(candidates, preferred_impl_id)
    if winner is not None:
        return _select(winner, product, target_version, reason)

    keys = sorted((c.product, c.version, c.impl_id) for c in remaining)
    raise AmbiguousConnectorResolution(
        f"resolution ambiguous after tie-break ladder for "
        f"(product={product!r}, version={target_version!r}); "
        f"candidates={keys}; set target.preferred_impl_id to one of them",
        candidates=keys,
    )


def _demote_wildcards(candidates: list[_Candidate]) -> list[_Candidate]:
    """Step 1 — versioned beats wildcard.

    When a v1 wildcard entry (registry key ``(product, "", "")``) and ≥1
    v2 versioned entries share the candidate list, demote the wildcard.
    The wildcard is the v1 backward-compat fallback (KubernetesConnector
    self-registers under both ``("k8s", "", "")`` and
    ``("k8s", "1.x", "k8s")`` so ``get_connector("k8s")`` keeps working
    for the ``/probe`` route); it should not compete on equal footing
    with a connector that names a concrete ``(version, impl_id)`` pair.
    Without this step, an unfingerprinted K8s target
    (target.fingerprint = None → target_version = None) leaves both
    entries in play, both score ``(_SPECIFICITY_UNBOUNDED, 0.0)`` on
    supported_version_range, operator_preference is absent, priorities
    tie, and ``AmbiguousConnectorResolution`` propagates as a bare-500
    to the operator (G0.14-T2 / signal 9). The rule generalizes to any
    future connector that uses the same double-registration shape.

    No-op (returns the input unchanged) when no wildcard is present.
    """
    non_wildcards = [c for c in candidates if c.version != "" or c.impl_id != ""]
    if non_wildcards and len(non_wildcards) < len(candidates):
        return non_wildcards
    return candidates


def _demote_lower_dispatch_tiers(candidates: list[_Candidate]) -> list[_Candidate]:
    """Step 1b — a more-dispatchable connector tier beats a less-dispatchable one.

    G0.28-T1 (#1967) generalised the original "hand-rolled beats auto-shim"
    rung to the tri-state dispatchability ladder
    (:func:`~meho_backplane.connectors.base.shim_kind`):

        ``"none"`` (hand-coded) > ``"profiled"`` > ``"bare"`` (auto-shim)

    Keep only the highest tier present and demote every lower-tier
    candidate. The two demotions this enforces:

    * **Hand-coded beats bare auto-shim** (the original #1750 fix). The
      spec-ingestion pipeline auto-registers a ``GenericRestConnector`` shim
      per ingested ``(product, version, impl_id)`` so a freshly ingested
      spec resolves before any per-product class exists. The shim's
      ``derive_supported_version_range(version)`` pins a *narrower* range
      around the exact ingested version than a hand-coded class's broad
      range, so without this rung the shim would win the
      most-specific-version-match step before ``priority`` is ever consulted
      — a stray probe ingest shadowing a shipped connector for everyone on a
      shared registry (v0.15.0 dogfood signal, #1750).
    * **Hand-coded beats profiled, profiled beats bare.** A
      :class:`~meho_backplane.connectors.profiled.ProfiledRestConnector`
      carries a bounded ``supported_version_range`` that can be narrower
      than a hand-coded class's broad range, so the same specificity-shadow
      footgun applies — a vetted profile must never out-resolve a bespoke
      hand-coded connector for the same label. Demoting by tier *before*
      the specificity step makes a hand-coded class always win, independent
      of version-range span or ``priority``; a profiled connector still
      beats a bare shim (it is dispatchable, the shim is not).

    When only one tier is present (the common case: a single hand-coded
    class, or a genuine catalog-first staging connector that is still only a
    bare shim), this is a no-op and the candidate set is returned unchanged
    so the lone candidate still resolves.

    Reads the tier off the class attribute via :func:`shim_kind`, so no
    ``operations/ingest/`` import is needed here at all — which also keeps
    the ``connectors/`` → ``operations/ingest/`` module edge off import time.
    """
    if any(shim_kind(c.cls) == "none" for c in candidates):
        kept = [c for c in candidates if shim_kind(c.cls) == "none"]
    elif any(shim_kind(c.cls) == "profiled" for c in candidates):
        kept = [c for c in candidates if shim_kind(c.cls) == "profiled"]
    else:
        # Only bare shims remain — nothing to demote against.
        return candidates
    if kept and len(kept) < len(candidates):
        return kept
    return candidates


def _match_operator_preference(
    candidates: list[_Candidate],
    preferred_impl_id: str | None,
) -> list[_Candidate]:
    """Step 3 — narrow to the operator/tenant-preferred candidate(s).

    Falls through (returns the input unchanged) when the override is
    unset or doesn't disambiguate — zero matches are ignored; multiple
    matches (the corner case where two impls share the preferred id) are
    returned so priority breaks the tie rather than the resolver raising.

    G0.16-T6 Finding C (#1312). Accept both the base ``impl_id``
    (``"harbor-rest"``) AND the versioned ``"{impl_id}-{version}"`` form
    (``"harbor-rest-2.x"``) — the latter is the canonical shape per
    ``docs/codebase/api-shape-conventions.md`` §3 and matches the
    ``connector_id`` string the dispatcher's ``parse_connector_id``
    round-trips through. Match on either alias against each candidate's
    ``impl_id``-or-``impl_id-version`` pair so an operator pinning the
    versioned form selects the connector that registered under the
    matching base/version pair.
    """
    if not preferred_impl_id:
        return candidates
    preferred = [
        c
        for c in candidates
        if c.impl_id == preferred_impl_id
        or (c.impl_id and c.version and f"{c.impl_id}-{c.version}" == preferred_impl_id)
    ]
    return preferred if preferred else candidates


def _run_tie_break_ladder(
    candidates: list[_Candidate],
    preferred_impl_id: str | None,
) -> tuple[_Candidate | None, str, list[_Candidate]]:
    """Apply the tie-break ladder to a non-empty candidate list.

    Returns ``(winner, reason, remaining)``:

    * ``winner`` — the single chosen candidate, or ``None`` if the ladder
      ended with two or more candidates still tied.
    * ``reason`` — the step that picked the winner
      (``"versioned_over_wildcard"`` / ``"hand_rolled_over_shim"`` /
      ``"profiled_over_shim"`` / ``"specificity"`` /
      ``"operator_preference"`` / ``"priority"``) or ``"ambiguous"``. The
      dispatch-tier rung reports ``"hand_rolled_over_shim"`` when a
      hand-coded class survived and ``"profiled_over_shim"`` when a profiled
      connector beat a bare shim (G0.28-T1 #1967).
    * ``remaining`` — the post-ladder candidate list. When ``winner`` is
      ``None`` the caller raises ``AmbiguousConnectorResolution`` with
      these as the candidates the operator must disambiguate.

    Each rung is a pure ``list[_Candidate] -> list[_Candidate]`` filter
    (see the ``_demote_*`` / ``_match_*`` helpers); this orchestrator
    runs them in order and short-circuits the moment a *demotion* rung
    narrows the field to a single candidate, recording the rung that
    resolved it. A rung that leaves the field untouched never claims
    credit — a lone candidate that no demotion rung acted on falls
    through to the specificity step (reason ``"specificity"``), matching
    the pre-refactor ``tie_break`` log value.
    """
    # Step 1 — versioned beats wildcard.
    demoted = _demote_wildcards(candidates)
    if len(demoted) < len(candidates):
        candidates = demoted
        if len(candidates) == 1:
            return candidates[0], "versioned_over_wildcard", candidates

    # Step 1b — a more-dispatchable tier beats a less-dispatchable one
    # (hand-coded > profiled > bare auto-shim; G0.28-T1 #1967).
    demoted = _demote_lower_dispatch_tiers(candidates)
    if len(demoted) < len(candidates):
        candidates = demoted
        # All survivors share the highest surviving tier; name the rung by
        # it so the resolution log distinguishes a hand-coded win from a
        # profiled-over-shim win.
        reason = (
            "hand_rolled_over_shim"
            if shim_kind(candidates[0].cls) == "none"
            else "profiled_over_shim"
        )
        if len(candidates) == 1:
            return candidates[0], reason, candidates

    # Step 2 — most-specific-version-match.
    best_score = min(c.specificity_score for c in candidates)
    candidates = [c for c in candidates if c.specificity_score == best_score]
    if len(candidates) == 1:
        return candidates[0], "specificity", candidates

    # Step 3 — operator/tenant preference.
    candidates = _match_operator_preference(candidates, preferred_impl_id)
    if len(candidates) == 1:
        return candidates[0], "operator_preference", candidates

    # Step 4 — connector class priority (higher wins).
    best_priority = max(c.cls.priority for c in candidates)
    candidates = [c for c in candidates if c.cls.priority == best_priority]
    if len(candidates) == 1:
        return candidates[0], "priority", candidates

    return None, "ambiguous", candidates


def resolve_target_version(target: Any) -> str | None:
    """Pull the target's product version from fingerprint or operator hint.

    Two sources, in priority order:

    1. ``target.fingerprint.version`` -- the *probed* version. The probe
       route persists ``FingerprintResult.model_dump(mode="json")`` to
       the ``Target.fingerprint`` column, so the ORM hands the resolver
       a ``Mapping``, not an object. Tests (and the module docstring's
       duck-typed contract) may instead supply an object exposing
       ``.version``. Read both shapes -- dict via key access, object
       via attribute access -- so a real probed target resolves the
       same way a duck-typed test target does. Reading only the
       attribute form (the prior behaviour) made every versioned
       connector unresolvable for every real target, since
       ``getattr(dict, "version", None)`` is always ``None``.
    2. ``target.version`` -- the *operator-asserted* version (G0.15-T6
       #1215). Falls back here when the fingerprint is absent or
       carries no ``version`` key. The column is operator-editable via
       :class:`~meho_backplane.targets.schemas.TargetCreate` /
       :class:`~meho_backplane.targets.schemas.TargetUpdate` so a fresh
       target can carry an explicit version *before* the first probe,
       breaking the chicken-and-egg the v0.7.0 dogfood surfaced (RDC
       #753, signal 6): every typed connector except K8s required
       ``fingerprint.version`` to resolve, but the probe needed the
       resolver to find a connector first. The wildcard registrations
       fanned out to every typed connector in the same PR are the
       second leg of the fix -- they keep an unfingerprinted target
       with ``version=None`` resolvable even when the operator does
       not know the version up-front.

    Probed version wins over operator-asserted version when both are
    set: the probe is the *reality check*, the operator hint is the
    *bootstrap*. Once the probe runs, its diagnosis supersedes whatever
    string the operator typed.
    """
    fp = getattr(target, "fingerprint", None)
    if fp is not None:
        fp_version = fp.get("version") if isinstance(fp, Mapping) else getattr(fp, "version", None)
        if isinstance(fp_version, str) and fp_version:
            return fp_version
    # G0.15-T6 fallback: operator-asserted version on the Target row.
    asserted = getattr(target, "version", None)
    if isinstance(asserted, str) and asserted:
        return asserted
    return None


def connector_serves_target(product: str, version: str, impl_id: str, target: Any) -> bool:
    """Return whether the connector registered as *(product, version, impl_id)* fits *target*.

    The same match :func:`resolve_connector` uses to build its candidate
    list: the target's product is *product*, and the target's version is
    inside the connector's ``supported_version_range`` (a connector with no
    range, or a wildcard entry, fits every version). The tie-break does not
    run, so ``True`` does not mean the resolver picks this connector.
    """
    if getattr(target, "product", None) != product:
        return False
    key = (product, version, impl_id)
    return any(
        (c.product, c.version, c.impl_id) == key
        for c in _filter_candidates(
            product,
            resolve_target_version(target),
            _target_tenant(target),
            probed_product=_probed_product(target),
        )
    )


def _probed_product(target: Any) -> str | None:
    """The product the last probe of *target* reported, or ``None``."""
    fp = getattr(target, "fingerprint", None)
    if fp is None:
        return None
    value = fp.get("product") if isinstance(fp, Mapping) else getattr(fp, "product", None)
    return value if isinstance(value, str) and value else None


def stale_openbao_probe_hint(target: Any) -> str | None:
    """A fix to name when a ``vault`` target may be an OpenBao server probed before 0.47.

    Before 0.47 a probe of OpenBao stored the product ``vault``. Since 0.47
    the OpenBao connector serves only a target whose stored product is
    ``openbao``, and the Vault connector serves only 1.x. So such a target
    matches no connector until it is probed again.
    """
    if getattr(target, "product", None) != "vault" or _probed_product(target) != "vault":
        return None
    version = resolve_target_version(target)
    try:
        if version is None or Version(version).major < 2:
            return None
    except InvalidVersion:
        return None
    name = getattr(target, "name", None)
    if not isinstance(name, str) or not name:
        return (
            "this may be an OpenBao server that was probed before 0.47; "
            "run `meho targets probe -- <target-name>` to detect it again"
        )
    # Call-time import: meho_backplane.operations.__init__ imports connectors.
    from meho_backplane.operations._cli_hint import format_meho_command

    own_line, cmd = format_meho_command(
        "targets probe",
        value_label="target name",
        value=name,
        positional_sep=True,
    )
    if cmd is not None:
        return (
            "this may be an OpenBao server that was probed before 0.47; "
            f"run {cmd} to detect it again"
        )
    return (
        "this may be an OpenBao server that was probed before 0.47; "
        f"probe the target again to detect it.{own_line}"
    )


def _fingerprint_product_fits(cls: type[Connector], probed_product: str | None) -> bool:
    """Whether *cls* serves a target whose probe reported *probed_product*."""
    return cls.fingerprint_products is None or probed_product in cls.fingerprint_products


def _target_tenant(target: Any) -> UUID | None:
    """Return the target's tenant, or ``None`` when it carries none."""
    tenant_id = getattr(target, "tenant_id", None)
    return tenant_id if isinstance(tenant_id, UUID) else None


def _supported_ranges_hint(product: str, tenant_id: UUID | None) -> str:
    """The version ranges the connectors of *product* declare, for an error message."""
    ranges = sorted(
        {
            f"{cls.impl_id or cls.product} supports {cls.supported_version_range}"
            + (
                f" (only {', '.join(sorted(cls.fingerprint_products))})"
                if cls.fingerprint_products
                else ""
            )
            for (entry_product, _v, _i), cls in connectors_for_tenant(tenant_id).items()
            if entry_product == product and cls.supported_version_range
        }
    )
    return f"; {'; '.join(ranges)}" if ranges else ""


def _version_in_range(version: Version | None, spec_str: str | None) -> bool:
    """Whether *version* is inside *spec_str*; ``True`` when either is unknown."""
    if version is None or not spec_str:
        return True
    try:
        return version in SpecifierSet(spec_str)
    except InvalidSpecifier:
        return True


def _parse_version(version: str | None) -> Version | None:
    """*version* as a :class:`Version`; ``None`` when unknown or not parseable.

    A version with build text after the number, such as PostgreSQL's
    ``13.16 (Debian 13.16-1.pgdg120+1)``, is read by its leading number, so
    the range check sees ``13.16`` and not an unknown version.
    """
    if version is None:
        return None
    try:
        return Version(version)
    except InvalidVersion:
        pass
    leading = _LEADING_VERSION.match(version)
    if leading is None:
        return None
    try:
        return Version(leading.group(1))
    except InvalidVersion:
        return None


def _wildcard_fits(cls: type[Connector], version: Version | None) -> bool:
    """Whether the wildcard row of *cls* fits a target of *version*."""
    return not cls.strict_version_range or _version_in_range(version, cls.supported_version_range)


def _filter_candidates(
    product: str,
    target_version: str | None,
    tenant_id: UUID | None,
    *,
    strict: bool = True,
    probed_product: str | None = None,
) -> list[_Candidate]:
    """Enumerate the registry entries *tenant_id* sees that match ``product`` and version.

    A class with :attr:`~meho_backplane.connectors.base.Connector.fingerprint_products`
    matches only when *probed_product* is in that set.
    """
    out: list[_Candidate] = []
    parsed_target_version = _parse_version(target_version)

    for key, cls in connectors_for_tenant(tenant_id).items():
        entry_product, entry_version, entry_impl_id = key
        if entry_product != product or not _fingerprint_product_fits(cls, probed_product):
            continue

        # G0.15-T6 (#1215). A v1-shape wildcard entry --
        # ``(product, "", "")`` -- always matches its product, regardless
        # of the connector class's ``supported_version_range`` attribute
        # and regardless of whether the target carries a version. The
        # registry-key shape is the authoritative wildcard signal here,
        # not the class attribute: the same class can register a
        # versioned entry alongside a wildcard entry (the K8s precedent
        # and the typed-connector fanout this Task ships), and the
        # wildcard's job is to keep ``no_connector`` from firing on a
        # fresh / unversioned target while the versioned entry still
        # carries the SpecifierSet filter for accurate matching once a
        # version is known. The resolver's
        # ``versioned_over_wildcard`` tie-break (step 1 in
        # :func:`_run_tie_break_ladder`) ensures the versioned candidate
        # wins whenever both are present. A class with
        # ``strict_version_range`` keeps its fallback for an unknown version
        # only: a known version outside its range does not match.
        if entry_version == "" and entry_impl_id == "":
            if strict and not _wildcard_fits(cls, parsed_target_version):
                continue
            out.append(
                _Candidate(
                    product=entry_product,
                    version=entry_version,
                    impl_id=entry_impl_id,
                    cls=cls,
                    specificity_score=(_SPECIFICITY_UNBOUNDED, 0.0),
                )
            )
            continue

        spec_str = cls.supported_version_range
        if spec_str:
            # Versioned advertisement — the connector must accept the
            # target's version. If the target version is unknown
            # (fingerprint missing), a versioned connector cannot match;
            # only the v1-style entries (no supported_version_range) are
            # eligible.
            if parsed_target_version is None:
                continue
            try:
                spec = SpecifierSet(spec_str)
            except InvalidSpecifier:
                # Unparseable advertisement — log and skip rather than
                # crashing resolution. The connector author has a bug to
                # fix; the resolver shouldn't be the surface that
                # surfaces it.
                _log.warning(
                    "connector_specifier_invalid",
                    product=entry_product,
                    version=entry_version,
                    impl_id=entry_impl_id,
                    cls=cls.__name__,
                    supported_version_range=spec_str,
                )
                continue
            if parsed_target_version not in spec:
                continue

        out.append(
            _Candidate(
                product=entry_product,
                version=entry_version,
                impl_id=entry_impl_id,
                cls=cls,
                specificity_score=_specificity_score(spec_str),
            )
        )
    return out


def _select(
    candidate: _Candidate,
    product: str,
    target_version: str | None,
    reason: str,
) -> type[Connector]:
    """Emit a resolution log line and return the chosen class."""
    _log.info(
        "connector_resolved",
        product=product,
        target_version=target_version,
        chosen_version=candidate.version,
        chosen_impl_id=candidate.impl_id,
        cls=candidate.cls.__name__,
        tie_break=reason,
    )
    return candidate.cls


def resolve_connector_or_label(
    target: Any, *, for_probe: bool = False
) -> tuple[type[Connector] | None, ResolutionLabel | None, str | None]:
    """Run :func:`resolve_connector` and translate exceptions to labels.

    Returns a 3-tuple ``(cls, label, exc_message)``:

    *for_probe* is passed to :func:`resolve_connector`.

    * ``(cls, None, None)`` — resolver picked a class.
    * ``(None, "no_connector", message)`` — :exc:`NoMatchingConnector`
      was raised; ``message`` is the exception's diagnostic text (which
      already names the target's ``(product, version)`` per the
      resolver's exception construction site).
    * ``(None, "ambiguous_connector", message)`` —
      :exc:`AmbiguousConnectorResolution` was raised; ``message`` is the
      diagnostic text (which already names the candidate set and the
      remediation step — set ``target.preferred_impl_id`` to one of
      them).

    Why this helper exists
    ----------------------

    The dispatcher's connector-resolution step and the ``/api/v1/targets/
    {name}/probe`` route both ask the same question — "does this target
    resolve to a registered connector?" — but they need to answer in
    different framings: the dispatcher returns a structured
    :class:`~meho_backplane.connectors.OperationResult` carrying the
    error code, while ``/probe`` raises a :class:`fastapi.HTTPException`
    carrying an HTTP status code. Both branches need the same yes/no/
    ambiguous classification before they format the response.

    The pre-G0.14 ``/probe`` route used the v1 :func:`get_connector`
    lookup and the dispatcher used the v2 :func:`resolve_connector` —
    same target, two different yes/no answers (consumer feedback signal
    19). This helper is the shared code
    path that closes that asymmetry: both callers now ask
    :func:`resolve_connector` the same way, and the labels above are the
    only output shape they can branch on.

    Note on the typed/composite dispatcher branch
    ---------------------------------------------

    The dispatcher only invokes the resolver for descriptors that have a
    target (``source_kind='ingested'`` always, ``source_kind in
    {'typed','composite'}`` when ``target is not None``). Module-level
    typed handlers with ``target is None`` never reach this helper —
    they don't need a connector instance. Callers that should skip
    resolution entirely (no target supplied for a typed handler that
    doesn't need one) make that decision *before* calling this helper.
    """
    try:
        cls = resolve_connector(target, for_probe=for_probe)
    except NoMatchingConnector as exc:
        return None, "no_connector", str(exc)
    except AmbiguousConnectorResolution as exc:
        return None, "ambiguous_connector", str(exc)
    return cls, None, None
