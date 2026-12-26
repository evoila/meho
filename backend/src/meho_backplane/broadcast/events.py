# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# code-quality-allow: pre-existing legacy debt not introduced by this task.
# The module was already >1000 lines (the wire-shape contract + the full op
# sensitivity classifier + redaction rules) before this task; #2908 only adds
# two op-ids to the fixed `_CREDENTIAL_WRITE_OPS` frozenset. Splitting the
# classifier out of the schema module is a behaviour-preserving refactor out
# of scope for a two-line allowlist pin and would balloon the review surface.

"""Broadcast event schema + PII classifier (G6.1-T2).

The publish-on-write hook (T3, #309) builds one :class:`BroadcastEvent`
per audited operation and ``XADD``\\ s it to ``meho:feed:{tenant_id}``.
T4 (#310) reads back from the same stream and serves it via SSE; T6
(#312) wraps the stream in an MCP resource. This module ships the
wire-shape contract and the sensitivity classifier that every
downstream consumer relies on.

PII discipline lives in :func:`classify_op` + :func:`redact_payload`.
The classifier is policy-locked by decision #3 in
``docs/decisions/locked-decisions.md`` — credential reads and audit-query
responses broadcast aggregate-only by default; everything else
broadcasts in full. Per-op opt-in to flip a sensitive class to full
detail is a G6.3 surface; T2 ships the conservative default.

Where the exact classes come from (#5579): a connector declares the
class of its own operations in its package
(``connectors/<name>/op_classes.py`` calls
:func:`meho_backplane.op_classes.declare_op_classes` at import). The
lists in this module name only the operations of the core connectors
(``vault``, ``keycloak``, ``secret``, ``targets``, ``topology``, and the
checks plane). Everything else is a pattern rule on the op id.

Why a classifier rather than a per-op annotation:

1. Sensitivity is mostly op-class-shaped. ``vault.kv.read`` is no more
   sensitive than ``vault.kv.list``; ``k8s.pod.list`` is no more
   sensitive than ``k8s.node.list``. A per-op flag would multiply
   the contract surface for no policy gain.
2. The classifier is one auditable function. A reviewer can read it in
   one sitting and verify policy compliance; scattered annotations on
   every op would require a registry walk.

Why aggregate-only-by-default for the sensitive classes:

* ``credential_read`` — even logging that ``vault.kv.read`` returned OK
  reveals which secret an operator touched. Path strings frequently
  carry environment names, target hostnames, or service identifiers
  that no SSE feed subscriber needs and that no Slack mirror channel
  should retain. Aggregate-only collapses every credential read into
  ``{op_class, result_status}`` — enough for "someone touched a
  credential at 14:23", not enough to reconstruct what.
* ``audit_query`` — the request filter is the most damaging thing to
  broadcast: it encodes whoever the querying operator was investigating
  and on what hunch. The response payload also carries the raw audit
  rows the query matched, which inherits every other op's sensitivity.
  Broadcasting only ``{op_class, result_status, row_count}`` keeps the
  team-coordination signal ("X just queried audit") without leaking
  the investigation target or the matched evidence.

References
----------

* Decision #3 — ``docs/decisions/locked-decisions.md``.
* MCP audit shape (G0.5-T5, the in-tree precedent for similar
  redaction discipline) —
  :func:`meho_backplane.mcp.audit.write_mcp_audit_row`.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from meho_backplane.op_classes import CREDENTIAL_OP_CLASSES, declared_op_class
from meho_backplane.redaction.engine import redact
from meho_backplane.redaction.resolver import get_default_policy

__all__ = [
    "HIDDEN_PARAM_MARKER",
    "BroadcastEvent",
    "classify_op",
    "has_snmp_word",
    "holds_hidden_param_values",
    "is_secret_name_value_pair",
    "is_secret_pair_name",
    "is_secret_param_name",
    "is_snmp_community_key",
    "number_name_is_secret",
    "redact_payload",
    "resolve_op_class",
    "resolve_operation_op_class",
    "scrub_broadcast_params",
    "scrub_secret_named_values",
]


#: Op ids of core connectors that classify as ``credential_read``: the
#: answer holds a secret. Membership is the signal, not a ``vault.kv.``
#: prefix, so a future ``vault.kv.stats`` (no secret content) is not
#: swept in. Every other connector declares its own credential reads in
#: its package (``connectors/<name>/op_classes.py``, read first by
#: :func:`classify_op` through :func:`~meho_backplane.op_classes.declared_op_class`).
_CREDENTIAL_READ_OPS: Final[frozenset[str]] = frozenset(
    {
        "vault.kv.read",
        "vault.kv.list",
        # #5230 -- the compare read. The backplane reads the secret values
        # itself to compare them and returns only same/different, so the
        # answer is value-free by construction. The pin makes the flight
        # recorder drop the vendor bodies of the read (they carry the
        # values) and collapses the broadcast to aggregate-only.
        "vault.kv.compare",
        # The read that returns only key names and metadata. The backplane
        # gets the values from Vault and drops them, so the pin keeps the
        # vendor bodies out of the flight recorder.
        "vault.kv.read_hidden",
    }
)

#: Op ids of core connectors that classify as ``credential_mint``. The
#: explicit pin comes before the write-suffix check so a ``.create`` op
#: that returns a new secret is not misclassified as plain ``write``.
#: Every op that returns a freshly-minted secret credential in its
#: response payload belongs in this class — the broadcast collapses to
#: aggregate-only so the secret never reaches the SSE stream or any Slack
#: mirror channel. Other connectors declare theirs in their own package
#: (for example ``harbor.robot.create`` in ``connectors/harbor/op_classes.py``).
_CREDENTIAL_MINT_OPS: Final[frozenset[str]] = frozenset(
    {
        # G11.7-T1 #1401 — Vault auth ops that make a new credential.
        # ``vault.token.create`` refuses every call and names
        # ``vault.token.create_and_store``;
        # ``vault.auth.approle.generate_secret_id`` stores the new SecretID
        # in Vault and answers with the place. Both collapse to
        # aggregate-only on the broadcast.
        "vault.token.create",
        "vault.auth.approle.generate_secret_id",
        # ``vault.token.create_and_store`` makes a Vault token and writes it
        # straight to a Vault KV path or a Kubernetes Secret; the handler
        # returns only the accessor, expiry, policies and destination.
        # Aggregate-only broadcast, and the flight recorder keeps no bodies
        # (the token rides in the Vault create response and in the write
        # request).
        "vault.token.create_and_store",
        # The handoff export returns a one-time handoff token: not the value,
        # but it can fetch the value once. Aggregate-only keeps it off the feed.
        "secret.handoff.export",
        # ``vault.kv.generate`` makes a new password and stores it in KV. The
        # answer holds only the place, but the call makes a credential, so it
        # waits for a person on every call like the other ops of this list.
        "vault.kv.generate",
    }
)

#: Op ids of core connectors that classify as ``credential_write``
#: (G11.7-T1 #1401). A credential-writing operation must be classed so
#: that its written value stays hidden from other operators: the broadcast
#: publisher ships ``params`` (request-side), and these ops carry the
#: secret in their *request params*, or send a secret read from Vault in
#: the request body. Unlike :data:`_CREDENTIAL_MINT_OPS` (secret in the
#: *response*), the secret is on the way in. Collapsing them to
#: aggregate-only keeps the team-coordination signal ("someone wrote a
#: credential at 14:23") without the secret material. The explicit pin
#: comes before the ``.write`` / ``.create`` / ``.update`` suffix branch so
#: these win over the plain ``write`` class.
#: Other connectors declare theirs in their own package (for example
#: ``k8s.secret.create`` in ``connectors/kubernetes/op_classes.py``).
#:
#: * ``vault.auth.userpass.write`` / ``vault.auth.userpass.update_password``
#:   — the userpass password is in ``params``.
#: * ``vault.kv.put`` — the KV-v2 secret ``data`` is in ``params`` (this
#:   op shipped pre-G11.7 classified as plain ``write``, which broadcast
#:   the written secret in full; reclassifying it here closes that latent
#:   leak — see ``docs/codebase/connectors-vault.md``).
#: * ``vault.kv.patch`` — same posture as ``vault.kv.put``: the merged
#:   fields ride in ``params`` (G3.15-T1 #1409). Without the explicit
#:   pin the ``.patch`` write-suffix would classify it plain ``write``
#:   and broadcast the partial secret in full.
_CREDENTIAL_WRITE_OPS: Final[frozenset[str]] = frozenset(
    {
        "vault.auth.userpass.write",
        "vault.auth.userpass.update_password",
        "vault.kv.put",
        "vault.kv.patch",
        # The handoff import carries the one-time handoff token in params.
        # The pin keeps it off the approval row (stored encrypted) and the feed.
        "secret.handoff.import",
        # G3.13-T4 #1406 — Keycloak user-credential write ops. Both source
        # the password from Vault (it is never an inline param), so the
        # request params carry only a Vault *path*. The pin is
        # defence-in-depth: should a future param-shape change ever place
        # credential material in params, the broadcast collapses to
        # aggregate-only rather than shipping it on the feed.
        "keycloak.user.create",
        "keycloak.user.reset_password",
        # The Keycloak login test. Its params carry only a Vault *path*
        # (``password_secret_ref``); the password is read in-process and sent
        # only in the token request BODY, and the token answer carries an
        # access and a refresh token. The pin sets body_recorded=false for its
        # flight-recorder spans, collapses the broadcast to aggregate-only and
        # keeps a waiting approval's params in the encrypted handoff store.
        "keycloak.user.check_login",
    }
)

#: Op-ids that classify as ``checks`` — the checks subsystem's own
#: state-change events: the Dashboard rollup edge (#2720) and the
#: evaluation-loop watchdog's stall/recovery pair (#2763). The checks
#: plane stopped publishing them to Broadcast in #3758 (checks keep their
#: own notification pipeline); the class stays so older entries still
#: classify the same way.
#:
#: An explicit allowlist, **not** a ``checks.`` prefix branch. The
#: ``/api/v1/checks/*`` gateway routes already own three shipped op-ids
#: under that prefix (``checks.assignment.put`` /
#: ``checks.assignment.get`` / ``checks.results.post``,
#: :data:`meho_backplane.api.v1.checks._CHECKS_OP_IDS`).
#:
#: What is *not* at risk is what those rows persist. All three routes
#: bind an explicit ``audit_op_class`` contextvar (``write`` / ``read`` /
#: ``write``), and
#: :func:`~meho_backplane.broadcast.overrides.resolve_broadcast_detail`
#: takes that ``op_class_override`` in preference to this function — the
#: same value the audit row stores in ``payload["op_class"]``, which is
#: what ``meho.audit.query`` filters on in SQL. So a prefix branch would
#: not move a single stored class, and no saved ``op_class=write`` query
#: would change its results.
#:
#: The hazard is on the **read** side. ``classify_op`` is re-run at render
#: time against the stored op-id by the audit drawer
#: (:mod:`meho_backplane.ui.routes.audit.routes`), where it
#: supplies the row's displayed class and badge and feeds
#: :func:`~meho_backplane.ui.routes.broadcast.aggregate_gate.is_aggregate_only`.
#: A prefix branch would therefore relabel every gateway row as
#: ``checks`` — retroactively, because that class is derived on read
#: rather than read back off the row — and would sweep in any future
#: non-transition ``checks.*`` op-id by construction, diluting the class
#: whose whole purpose is surfacing rare transition edges.
#:
#: The allowlist is the same idiom :data:`_CREDENTIAL_MINT_OPS` uses for
#: the same reason: an exact pin that beats a broader structural match.
_CHECK_EVENT_OPS: Final[frozenset[str]] = frozenset(
    {
        "checks.transition",
        "checks.scheduler_stalled",
        "checks.scheduler_recovered",
    }
)

#: Op-id suffixes that imply mutation. Append to this tuple when a new
#: write-shaped verb spelling lands. ``.put`` is the KV-v2 write verb
#: (``vault.kv.put`` — G3.3-T1 #545); without it a secret write would
#: fall through to ``other`` and broadcast its full params, leaking the
#: written secret payload to every operator. Order doesn't matter —
#: :meth:`str.endswith` accepts a tuple and short-circuits on the
#: first match.
_WRITE_SUFFIXES: Final[tuple[str, ...]] = (
    ".create",
    ".update",
    ".delete",
    ".patch",
    ".put",
    # ``.write`` is the Vault mutating-write verb spelling for the auth
    # and sys-policy surfaces (G3.15 #1410/#1411): ``vault.auth.approle.write``
    # creates an AppRole (no secret in params → plain ``write``),
    # ``vault.sys.policy.write`` writes a policy document. Without this
    # suffix they fall through to ``other`` and broadcast their full
    # params. The secret-bearing ``.write`` ops
    # (``vault.auth.userpass.write`` / ``vault.auth.userpass.update_password``)
    # are pinned in :data:`_CREDENTIAL_WRITE_OPS`, which ``classify_op``
    # consults BEFORE this suffix branch, so this addition never downgrades
    # a credential write to plain ``write``.
    ".write",
    # bind9 record-write verbs (G3.4-T3 #589). The bind9 connector
    # uses ``.add`` / ``.remove`` rather than ``.create`` / ``.delete``
    # to match the consumer wrapper's verb shape (``--add-a-record``
    # / ``--remove-record``). Without these suffixes ``classify_op``
    # would fall through to ``other`` and the broadcast classifier
    # would emit the full param dict (including the rdata) as a
    # ``other``-class event rather than redact under the ``write``
    # branch.
    ".add",
    ".remove",
    # keycloak role-mapping privilege-grant verb (G3.13-T4 #1406).
    # ``keycloak.role_mapping.assign`` is a mutating privilege grant; its
    # params (user id/username + role names) carry no secret, so the plain
    # ``write`` class (full detail) is correct — but without this suffix it
    # falls through to ``other``. Classifying it ``write`` keeps the feed's
    # mutation signal accurate.
    ".assign",
    # RKE2 node service-restart verb (G-Node/RKE2-T3 #2430).
    # ``rke2.node.service.restart`` is a disruptive mutation; its params
    # (a single allow-listed unit name) carry no secret, so the plain
    # ``write`` class (full detail) is correct — but without this suffix it
    # falls through to ``other`` and broadcasts the full param dict as an
    # unclassified event. Classifying it ``write`` keeps the mutation signal
    # accurate on the feed.
    ".restart",
)

#: Exact-match op ids of core connectors that classify ``write`` despite
#: not carrying a write-shaped verb suffix. An exact pin, not a new
#: suffix, for two reasons:
#:
#: * :data:`_MEHO_FLAT_WRITE_SUFFIXES` is auto-derived from
#:   :data:`_WRITE_SUFFIXES` by ``.`` → ``_``, so a new dotted suffix
#:   (say ``.set``) would also add ``_set`` to the flat MCP-tool arm and
#:   silently relabel ``meho_``-prefixed ops such as
#:   ``meho_broadcast_overrides_set`` from ``other`` to ``write``.
#: * A suffix can collide with a genuine read. ``.refresh`` is shared by
#:   ``topology.refresh`` (a read that emits only aggregate node/edge
#:   counts, explicitly stored ``op_class="read"``), and because
#:   :func:`classify_op` re-runs at render time on stored op-ids a
#:   blanket suffix would silently relabel every historical
#:   ``topology.refresh`` row as ``write`` in the console drawers.
#:
#: Same exact-pin idiom as :data:`_CHECK_EVENT_OPS` /
#: :data:`_CREDENTIAL_MINT_OPS`: a precise pin that beats a broader
#: structural match. Other connectors declare theirs in their own package
#: (for example ``argocd.app.sync`` in ``connectors/argocd/op_classes.py``).
_WRITE_OPS: Final[frozenset[str]] = frozenset(
    {
        # keycloak group-lifecycle writes (#3280) whose op-id suffix is not
        # one of _WRITE_SUFFIXES (``.update_attributes`` / ``.add`` /
        # ``.remove``): pin them ``write`` so a group mutation shows as a
        # mutation on the feed. Group attributes are not secret material, so
        # these stay plain ``write`` (never ``credential_write``);
        # ``keycloak.group.create`` already classifies write via its
        # ``.create`` suffix.
        "keycloak.group.update_attributes",
        "keycloak.group.member.add",
        "keycloak.group.member.remove",
        # keycloak per-user session logout (#3851): a mutation (it ends live
        # sessions) whose ``.logout`` suffix is not a write suffix. Its params
        # are a user id or username only, so plain ``write``.
        "keycloak.user.logout",
        # MEHO's own registry writes, run through the dispatcher on synthetic
        # connectors. None of their verbs is a write suffix, so without a pin
        # they showed as ``other``. Their params carry no secret material
        # (``targets.register`` takes a ``secret_ref`` path, never a secret).
        "targets.register",
        "topology.annotate",
        "topology.unannotate",
        "topology.bulk_import",
        "topology.create_node",
        "topology.delete_node",
    }
)

#: Op-id suffixes that imply non-mutating read. ``.ls`` and ``.about``
#: are the CLI-shaped verbs (``meho vsphere ls``, ``meho meho about``)
#: that the connector layer maps to the same read class as ``.list`` /
#: ``.get`` / ``.info``. ``.health`` and ``.seal_status`` are the Vault
#: ``sys`` diagnostics verbs (G3.3-T2 #546): non-mutating cluster-state
#: reads with no secret content, so they broadcast at the same
#: ``read`` sensitivity as ``.list`` rather than falling through to
#: the full-detail ``other`` class. ``.versions`` is the KV-v2
#: version-metadata browse (``vault.kv.versions`` — G3.3-T1 #545): a
#: read of metadata only (no secret values), so it likewise classifies
#: ``read`` rather than ``credential_read``. ``.vulnerabilities`` is the
#: Harbor per-artifact CVE-list read (``harbor.artifact.vulnerabilities`` --
#: #2857): a non-mutating supply-chain read whose noun suffix (like
#: ``.health`` / ``.versions``) would otherwise fall through to the
#: full-detail ``other`` class rather than broadcast at the same ``read``
#: sensitivity as its ``harbor.artifact.info`` sibling. ``.summary`` is the
#: Harbor project storage-occupancy read (``harbor.project.summary`` — #2858):
#: a non-mutating quota/usage read whose noun suffix (like ``.health`` /
#: ``.versions``) would otherwise fall through to the full-detail
#: ``other`` class rather than broadcast at the same ``read`` sensitivity
#: as its ``harbor.project.info`` sibling. Adding it also reclassifies
#: any other ``*.summary`` metrics read from ``other`` to ``read`` —
#: the correct class for a non-mutating read; neither class is sensitive
#: (:data:`~meho_backplane.broadcast.overrides._SENSITIVE_OP_CLASSES`),
#: so the broadcast detail level is unchanged for it. ``.ha_status`` and
#: ``.autopilot_state`` are the Vault cluster-wide node reads
#: (``vault.sys.ha_status`` / ``vault.sys.raft.autopilot_state``): like
#: ``.health`` / ``.seal_status`` they carry no secret content and no
#: params, so they broadcast as ``read``.
_READ_SUFFIXES: Final[tuple[str, ...]] = (
    ".list",
    ".info",
    ".get",
    ".about",
    ".ls",
    ".health",
    ".seal_status",
    ".ha_status",
    ".autopilot_state",
    ".versions",
    ".vulnerabilities",
    ".summary",
)

#: Underscore-spelled mirrors of the dotted verb suffixes, applied only to
#: ``meho_``-prefixed op-ids (MEHO's own MCP tool names after the #2745
#: rename to the Anthropic tool-name pattern ``^[a-zA-Z0-9_-]{1,64}$``).
#: Derived from the dotted tuples rather than hand-listed so the two verb
#: policies can never drift apart.
_MEHO_FLAT_WRITE_SUFFIXES: Final[tuple[str, ...]] = tuple(
    suffix.replace(".", "_") for suffix in _WRITE_SUFFIXES
)
_MEHO_FLAT_READ_SUFFIXES: Final[tuple[str, ...]] = tuple(
    suffix.replace(".", "_") for suffix in _READ_SUFFIXES
)


class BroadcastEvent(BaseModel):
    """One broadcast event — exactly one per audited operation.

    The publish-on-write hook (T3) constructs an instance per audit-log
    write; ``XADD meho:feed:{tenant_id}`` carries it onto the per-tenant
    Valkey stream. SSE subscribers (T4) and MCP resource readers (T6)
    deserialise back to this shape.

    The model is **frozen** (``ConfigDict(frozen=True)``) — attribute
    reassignment (``event.payload = new_dict``) raises ``ValidationError``,
    mirroring the chassis
    :class:`~meho_backplane.auth.operator.Operator` pattern.
    ``frozen=True`` is **faux-immutability** in pydantic v2: nested
    mutable values like the ``payload`` dict CAN still be mutated in
    place — ``event.payload["k"] = "v"`` succeeds silently because it
    mutates the inner dict object rather than reassigning the
    attribute. Downstream consumers MUST NOT mutate ``payload``
    between construction and publish. The PII contract is enforced
    upstream by the publisher calling :func:`redact_payload` *before*
    construction, not by the model itself. A future tightening to
    ``Mapping[str, Any]`` + ``types.MappingProxyType`` would close
    the in-place-mutation door but requires a coordinated change to
    T3 / T4 / T6 deserialisation and is out of scope for T2.

    ``payload`` is **always** the redacted view per
    :func:`redact_payload` — callers MUST NOT pass raw params here.
    The class can't enforce this from the type system alone (any
    ``dict[str, Any]`` satisfies the annotation), so the contract is
    documented in the publisher's docstring (T3) and verified by
    integration tests that read back from the stream and assert
    forbidden keys are absent.
    """

    model_config = ConfigDict(frozen=True)

    #: G0.16-T6 Finding F (#1312) discriminator per
    #: ``docs/codebase/api-shape-conventions.md`` §6. Every entry on
    #: ``meho:feed:{tenant_id}`` carries a top-level ``kind`` field that
    #: consumers switch on:
    #:
    #: * ``"operation"`` -- audit-driven :class:`BroadcastEvent` (this
    #:   class), one per audited operation.
    #: * ``"agent_announcement"`` -- agent-authored
    #:   :class:`~meho_backplane.broadcast.agent_events.AgentAnnouncementEvent`,
    #:   published via ``meho_broadcast_announce``.
    #:
    #: Default value, not :class:`typing.Literal`-pinned, so the
    #: history-parser's switch-on-``kind`` covers two cases under a
    #: single read path: (a) post-migration entries XADD'd by the
    #: current publisher (``kind: "operation"`` written on the wire),
    #: and (b) pre-migration entries written before this field
    #: existed -- those entries lack ``kind`` on the wire, and the
    #: parser infers ``"operation"`` from the absence of
    #: ``"agent_announcement"``-shape fields. The historical
    #: ``event_kind`` field on the sibling agent-announcement class
    #: stays accepted on read as a backward-compatible alias.
    kind: str = "operation"

    event_id: UUID
    ts: datetime
    tenant_id: UUID
    principal_sub: str
    #: Best-effort from the JWT's ``name`` claim cached at audit-write
    #: time. Many JWTs ship without a ``name`` claim; the publisher
    #: must be able to omit this field without forcing every call site
    #: to pass an explicit ``None``. Same reasoning for ``target_name``.
    principal_name: str | None = None
    target_name: str | None = None
    op_id: str
    #: One of ``"read"`` / ``"write"`` / ``"credential_read"`` /
    #: ``"credential_mint"`` / ``"credential_write"`` / ``"audit_query"``
    #: / ``"approval"`` / ``"checks"`` / ``"other"``. Usually derived
    #: from :func:`classify_op` at publish time — but a route that binds
    #: the ``audit_op_class`` contextvar overrides it:
    #: :func:`~meho_backplane.broadcast.overrides.resolve_broadcast_detail`
    #: takes ``op_class_override`` in preference to :func:`classify_op`,
    #: and the same value is what the audit row persists under
    #: ``payload["op_class"]``.
    op_class: str
    #: One of ``"ok"`` / ``"error"`` / ``"denied"``. The handler
    #: produces it; the broadcast publisher does not re-classify.
    result_status: str
    #: FK to ``audit_log.id``. The broadcast event is downstream of the
    #: audit write — audit is the canonical record, broadcast is the
    #: real-time view. A subscriber that wants the full untruncated row
    #: queries audit_log by this id.
    audit_id: UUID
    #: Redacted view per :func:`redact_payload`. NEVER raw params for
    #: ``credential_read``, ``credential_mint``, ``credential_write``, or
    #: ``audit_query`` classes — the redaction contract is upstream of
    #: this field.
    payload: dict[str, Any] = Field(default_factory=dict)
    #: RFC 8693 actor (the acting agent) when the operation ran under a
    #: user-initiated agent delegation, ``None`` for a direct human
    #: request or an autonomous (self-authenticated) agent run. Projected
    #: at publish time from the same
    #: :func:`~meho_backplane.auth.delegation.resolve_actor_sub` the
    #: sibling ``audit_log`` writer reads, so a feed reader can tell a
    #: delegated agent's work (``actor_sub`` = agent, ``principal_sub`` =
    #: human) from the human's own. Server-derived and trusted — no
    #: untrusted-prose envelope applies.
    actor_sub: str | None = None
    #: Agent-run session id when the operation was dispatched from inside
    #: an agent loop (the run id doubles as the session id), ``None``
    #: otherwise. Groups every operation a single run produced —
    #: projected from :data:`~meho_backplane.operations._audit.agent_session_id_var`,
    #: the same contextvar the ``audit_log.agent_session_id`` column reads.
    agent_session_id: UUID | None = None
    #: External change-ticket reference (a GitHub issue, Jira key, CR id)
    #: correlating the operation to the out-of-band record that authorised
    #: it, ``None`` when unbound. Projected from
    #: :data:`~meho_backplane.operations._audit.work_ref_var`, the same
    #: contextvar the ``audit_log.work_ref`` column reads.
    work_ref: str | None = None


# code-quality-allow: flat order-significant op-id classifier; length is the
# explanatory match-order docstring, not branching. Pre-existing >100 (126 on
# main); #2406 only adds the `net.` prefix to an existing read tuple.
def classify_op(op_id: str) -> str:
    """Map an op-id to one of the sensitivity classes.

    Match order is policy-significant:

    0. The class the op's own connector declared, if any
       (:func:`~meho_backplane.op_classes.declared_op_class`, filled by
       each ``connectors/<name>/op_classes.py`` at import). A declared
       class is exact and wins over every rule below. The server imports
       every connector package at start, so the declarations are in
       place before the first call is classified.
    1. ``credential_read`` — explicit allowlist first so a hypothetical
       future ``vault.kv.audit-list`` (audit metadata, not secret
       content) could opt out by being absent from
       :data:`_CREDENTIAL_READ_OPS` and falling through to the suffix
       check.
    2. ``credential_mint`` — explicit allowlist for ops that return a
       freshly-minted secret in their response payload (e.g.
       ``vault.token.create``, ``secret.handoff.export``). Checked before
       the ``.create`` suffix so the allowlist wins over the
       mutation-suffix branch.
    3. ``credential_write`` — explicit allowlist for write ops whose
       *request params* carry a secret (e.g.
       ``vault.auth.userpass.write``, ``vault.kv.put``,
       ``secret.handoff.import``). Checked before the write-suffix branch
       so the secret-bearing params collapse to aggregate-only instead
       of broadcasting in full under the plain ``write`` class
       (G11.7-T1 #1401).
    4. ``audit_query`` — every op-id with the ``audit.``,
       ``meho.audit.``, or ``meho_audit_`` prefix classifies as
       audit_query regardless of the verb suffix. The ``meho_audit_``
       arm catches the admin replay meta-tool (``meho_audit_replay``,
       G8.2-T6 #1014, renamed from ``meho.audit.replay`` in #2745):
       the MCP broadcast path classifies via ``classify_op(op_id)``
       with the tool name verbatim, so without this arm the replay
       tool would fall through to ``other`` and broadcast its full
       ``ReplayNode`` payload instead of the aggregate-only view. The
       dotted ``meho.audit.`` arm stays because this function is
       re-run at render time on *stored* op-ids — pre-#2745 rows keep
       their dotted identity forever.
    4b. ``approval`` — every op-id with the ``approval.`` prefix
       (``approval.pending`` / ``.approved`` / ``.rejected`` /
       ``.expired``, and the ``approval.*`` audit op-ids) classifies as
       the dedicated ``approval`` class, so an ``op_class=approval``
       audit filter finds the lifecycle rows rather than mixing them
       with every unclassified op under ``other``. The class is **not** sensitive
       (``approval.*`` payloads carry only ``connector_id`` / ``op_id`` /
       ``decision`` / the request id, never secret material), so it
       stays full-detail like ``other`` did -- see
       :data:`~meho_backplane.broadcast.overrides._SENSITIVE_OP_CLASSES`.
    4c. ``checks`` — the checks subsystem's own state-change events
       (:data:`_CHECK_EVENT_OPS`; ``checks.transition`` from #2720
       plus #2763's ``checks.scheduler_stalled`` /
       ``checks.scheduler_recovered`` watchdog pair; no longer published
       since #3758).
       Its own class for the same reason ``approval`` has one: a feed
       watcher filters ``op_class=checks`` server-side to follow
       Dashboard rollup edges without reading every unclassified op.
       Matched by **exact membership**, not by ``checks.`` prefix — the
       ``/api/v1/checks/*`` gateway routes already own op-ids under that
       prefix, and because this function is re-run at render time on the
       stored op-id, a prefix branch would relabel their rows (historical
       ones included) in the drawers; see :data:`_CHECK_EVENT_OPS` for
       the full rationale. Not sensitive (the payload is dashboard id /
       name / the two states), so it stays full-detail.
    5. ``read`` / ``write`` — HTTP-method-prefixed ingested op IDs
       (e.g. ``GET:/api/v2.0/systeminfo``). ``GET:`` and ``HEAD:``
       map to ``read``; ``POST:``, ``PUT:``, ``PATCH:``, ``DELETE:``
       map to ``write``. Checked before the dot-suffix branches since
       ingested ops carry no meho verb suffix. The ``net.`` product
       prefix (the synthetic network-diagnostics connector, #2406)
       rides the ``read`` arm here: every ``net.*`` op is a
       non-mutating probe, matched by prefix because its verbs are
       underscore-joined (``net.tcp_check``), so a dotted read suffix
       never matches.
    6. ``write`` — the exact-match :data:`_WRITE_OPS` pins (the
       keycloak group / logout verbs and MEHO's own registry writes
       such as ``targets.register``, pinned rather than made global
       suffixes to avoid a flat-mirror bleed onto ``meho_``-prefixed ops
       and a ``.refresh``-style collision with a read — see
       :data:`_WRITE_OPS`) OR the mutation suffixes (``.create`` /
       ``.update`` / ``.delete`` / ``.patch`` / ``.put`` / ``.write`` /
       ``.add`` / ``.remove`` / ``.assign`` / ``.restart``).
       The declared classes (step 0) and the ``_CREDENTIAL_WRITE_OPS``
       allowlist (step 3) run first, so a secret-bearing op like
       ``vault.auth.userpass.write`` or ``rke2.node.config.update``
       (``.update``-shaped, token-bearing patch, declared by the rke2
       connector) keeps its ``credential_write`` class.
    7. ``read`` — non-mutating verb suffixes (``.list`` / ``.info`` /
       ``.get`` / ``.about`` / ``.ls`` / ``.health`` / ``.seal_status``
       / ``.versions`` / ``.summary``). ``.read`` is deliberately **not** a read
       suffix: it would over-match the ``credential_read``-allowlisted
       ``vault.kv.read`` (the allowlist wins, but the exclusion keeps
       the policy single-sourced) and would reclassify the auth-config
       ``.read`` ops that intentionally broadcast as ``other``.
    6b/7b. ``write`` / ``read`` for MEHO's own flat MCP tool names —
       #2745 renamed the dotted ``meho.*`` MCP tools to
       underscore-only names (``meho.sensor.list`` →
       ``meho_sensor_list``) to satisfy the Anthropic tool-name
       pattern ``^[a-zA-Z0-9_-]{1,64}$``. The MCP broadcast path
       classifies on the tool name verbatim, so a scoped arm mirrors
       the dotted verb-suffix policy for ``meho_``-prefixed op-ids
       using underscore-spelled suffixes derived from the same tuples
       (:data:`_WRITE_SUFFIXES` / :data:`_READ_SUFFIXES` — single
       source, stays in lockstep). Scoped by prefix so no other flat
       op-id (``call_operation``, ``add_to_memory``, …) is
       reclassified, and terminal — a ``meho_`` name that matches no
       verb suffix is ``other`` without consulting the dotted arms
       (it cannot match them anyway; the early return just makes the
       scoping explicit).
    8. ``other`` — everything else. Falls through to full-detail
       broadcast per decision #3.

    Examples
    --------

    >>> classify_op("vault.kv.read")
    'credential_read'
    >>> classify_op("secret.handoff.export")
    'credential_mint'
    >>> classify_op("vault.token.create")
    'credential_mint'
    >>> classify_op("vault.auth.userpass.write")
    'credential_write'
    >>> classify_op("vault.kv.put")
    'credential_write'
    >>> classify_op("audit.query")
    'audit_query'
    >>> classify_op("meho_audit_replay")
    'audit_query'
    >>> classify_op("approval.pending")
    'approval'
    >>> classify_op("approval.approved")
    'approval'
    >>> classify_op("checks.transition")
    'checks'
    >>> classify_op("checks.assignment.put")
    'write'
    >>> classify_op("GET:/api/v2.0/systeminfo")
    'read'
    >>> classify_op("DELETE:/api/v2.0/projects/myproj/repositories/myrepo")
    'write'
    >>> classify_op("net.tcp_check")
    'read'
    >>> classify_op("k8s.pod.list")
    'read'
    >>> classify_op("k8s.namespace.create")
    'write'
    >>> classify_op("keycloak.user.logout")  # exact-match pin, not a suffix
    'write'
    >>> classify_op("topology.refresh")  # a read: .refresh is deliberately not global
    'other'
    >>> classify_op("targets.register")  # registry write, exact-match pin
    'write'
    >>> classify_op("some.unknown.op")
    'other'
    >>> classify_op("meho_audit_replay")
    'audit_query'
    >>> classify_op("meho_sensor_list")
    'read'
    >>> classify_op("meho_sensor_create")
    'write'
    >>> classify_op("meho_broadcast_watch")
    'other'
    >>> classify_op("meho.sensor.list")  # pre-#2745 stored rows re-render unchanged
    'read'
    """
    declared = declared_op_class(op_id)
    if declared is not None:
        return declared
    if op_id in _CREDENTIAL_READ_OPS:
        return "credential_read"
    if op_id in _CREDENTIAL_MINT_OPS:
        return "credential_mint"
    if op_id in _CREDENTIAL_WRITE_OPS:
        return "credential_write"
    if op_id.startswith(("audit.", "meho.audit.", "meho_audit_")):
        return "audit_query"
    # Approval-queue lifecycle events (approval.pending / .approved /
    # .rejected / .expired). Their own class so the approvals console
    # bell can filter the SSE bridge to op_class=approval (#1778);
    # not sensitive, so it stays full-detail like the `other` fall-through.
    if op_id.startswith("approval."):
        return "approval"
    # Checks-subsystem state-change events (checks.transition), so a feed
    # watcher can filter op_class=checks for Dashboard rollup edges (#2720).
    # Exact membership, not a `checks.` prefix: the /api/v1/checks/* gateway
    # routes own op-ids under that prefix and keep their existing classes.
    if op_id in _CHECK_EVENT_OPS:
        return "checks"
    # Ingested ops use HTTP-method prefixes (e.g. "GET:/api/v2.0/systeminfo");
    # GET/HEAD are safe reads by HTTP semantics. The synthetic net.* probes
    # (#2406) ride the same arm: every net.* op is a non-mutating
    # reachability probe, and it's matched by product prefix (not verb
    # suffix) because the verbs are underscore-joined (`net.tcp_check`), so
    # a dotted read suffix like `.check` never matches the `tcp_check`
    # segment. Checked after the explicit allowlists so credential_mint pins
    # still win.
    if op_id.startswith(("GET:", "HEAD:", "net.")):
        return "read"
    if op_id.startswith(("POST:", "PUT:", "PATCH:", "DELETE:")):
        return "write"
    # MEHO's own flat MCP tool names (#2745: dotted meho.* → meho_*, per the
    # Anthropic tool-name pattern). Mirrors the dotted verb-suffix policy with
    # underscore spellings derived from the same tuples; scoped to the meho_
    # prefix so no other flat op-id is reclassified, and terminal so the
    # scoping is explicit (a dotless name can't match the dotted arms anyway).
    if op_id.startswith("meho_"):
        if op_id.endswith(_MEHO_FLAT_WRITE_SUFFIXES):
            return "write"
        if op_id.endswith(_MEHO_FLAT_READ_SUFFIXES):
            return "read"
        return "other"
    if op_id in _WRITE_OPS or op_id.endswith(_WRITE_SUFFIXES):
        return "write"
    if op_id.endswith(_READ_SUFFIXES):
        return "read"
    return "other"


#: Classes :func:`resolve_op_class` never lets a declared class replace:
#: they decide that the broadcast shows only an aggregate (decision #3).
_SECRET_SHAPE_CLASSES: Final[frozenset[str]] = CREDENTIAL_OP_CLASSES | {"audit_query"}


def resolve_op_class(op_id: str, declared: str | None = None) -> str:
    """Return the one op class an audit row and its broadcast event both carry.

    Every audit writer (HTTP middleware, MCP handler, dispatcher) and every
    broadcast publisher calls this, so the two records of one call can never
    disagree on the class.

    * *declared* is the class the caller states for the op: the MCP tool's
      ``op_class``, or a route's ``audit_op_class``. It wins over the class
      :func:`classify_op` derives from the op id, because a tool name like
      ``list_targets`` carries no verb suffix the classifier knows.
    * The one exception: when :func:`classify_op` says the op touches
      credentials or the audit log, that class wins. A declared class can
      never turn an aggregate-only broadcast into a full one.
    * With no *declared* class, the derived class is the answer.

    >>> resolve_op_class("list_targets", "read")
    'read'
    >>> resolve_op_class("list_targets")
    'other'
    >>> resolve_op_class("vault.kv.read", "read")
    'credential_read'
    """
    derived = classify_op(op_id)
    if declared and derived not in _SECRET_SHAPE_CLASSES:
        return declared
    return derived


#: Source kinds of hand-written operations: typed operations and multi-step
#: (composite) operations. Ingested operations get their class from the
#: HTTP method in their op id instead.
_HAND_WRITTEN_SOURCE_KINDS: Final[frozenset[str]] = frozenset({"typed", "composite"})

#: Risk levels of an operation that changes something.
_CHANGE_SAFETY_LEVELS: Final[frozenset[str]] = frozenset({"caution", "dangerous", "destructive"})


def resolve_operation_op_class(
    op_id: str,
    *,
    source_kind: str,
    safety_level: str | None,
    stored_op_class: str | None = None,
) -> str:
    """Return the class of one run of a registered operation.

    The dispatcher stores this class on the audit row, and the announce
    gate, the announce reminder and the target activity warning use it.
    So all four always agree.

    A hand-written (typed or multi-step) operation states its risk level
    where it is registered. That risk level is the declared class that goes
    to :func:`resolve_op_class`. The last word of the op id is not enough:
    reads like ``vmware.host.usage`` and writes like
    ``vmware.composite.vm.destroy`` end in words :func:`classify_op` does
    not know.

    * Risk level ``caution`` or higher: the class is ``write``.
    * Risk level ``safe``: the class is ``read`` when :func:`classify_op`
      knows nothing better (``other``). A ``safe`` operation that does make
      the target do work is pinned in :data:`_WRITE_OPS`.
    * The credential and audit-query classes always win, as in
      :func:`resolve_op_class`.
    * Ingested operations, and a row with no risk level, keep
      ``classify_op(op_id)``, unless the row stores a class
      (*stored_op_class*, set by a connector's safety floor at ingest).
      The stored class is a declared class: it never replaces a
      credential or audit class that the op id already gives.

    >>> resolve_operation_op_class("vmware.host.usage", source_kind="typed", safety_level="safe")
    'read'
    >>> resolve_operation_op_class(
    ...     "vmware.composite.vm.destroy", source_kind="composite", safety_level="destructive"
    ... )
    'write'
    >>> resolve_operation_op_class("vault.kv.read", source_kind="typed", safety_level="caution")
    'credential_read'
    >>> resolve_operation_op_class("POST:/vcenter/vm", source_kind="ingested", safety_level="safe")
    'write'
    """
    declared: str | None = None
    if source_kind in _HAND_WRITTEN_SOURCE_KINDS:
        if safety_level in _CHANGE_SAFETY_LEVELS:
            declared = "write"
        elif safety_level == "safe" and classify_op(op_id) == "other":
            declared = "read"
    if stored_op_class is not None:
        declared = stored_op_class
    return resolve_op_class(op_id, declared)


def _maybe_row_count(raw_params: dict[str, Any]) -> int | None:
    """Extract ``row_count`` from the publisher's combined params dict.

    The publish-on-write hook (T3) merges request params and response
    summary into one dict before calling :func:`redact_payload`. For
    ``audit_query`` ops the response carries a ``row_count`` field
    (per the G8 audit-query API in #334); for older or non-conforming
    callers it may be absent.

    Returns ``None`` rather than ``0`` when the field is missing so
    subscribers can distinguish "the query matched zero rows" from
    "the publisher didn't surface a count". Coerces to ``int`` defensively
    — a stringified count from a JSON round-trip would otherwise serialise
    back as a string.
    """
    raw = raw_params.get("row_count")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def redact_payload(
    op_class: str,
    raw_params: dict[str, Any],
    result_status: str,
    *,
    detail: Literal["full", "aggregate"] | None = None,
) -> dict[str, Any]:
    """Return the broadcast-safe payload view for *op_class*.

    Three shapes -- selected by the *effective* detail rather than the
    op_class alone:

    * **Aggregate**, sensitive class (``audit_query``) →
      ``{op_class, result_status, row_count}``. The audit-query
      aggregate retains the response row-count -- a useful
      team-coordination signal -- but never the filter or matched rows.
    * **Aggregate**, any other class →
      ``{op_class, result_status}``. The same shape G6.1's
      ``credential_read`` default used; pulled out as the universal
      aggregate when a tenant rule downgrades a normally-full op
      (e.g. ``k8s.configmap.info`` scoped to ``kube-system``).
    * **Full** →
      ``{op_class, params=raw_params, result_status}``. Full request
      detail; nested objects pass through verbatim. Used by the
      everything-else default and also by the G6.3 ``request_override``
      branch that upgrades a sensitive class to full detail per
      operator opt-in.

    *detail* is the G6.3-T2 (#379) extension. When ``None`` (the
    pre-G6.3 default), the function falls back to decision #3 of
    ``docs/decisions/locked-decisions.md`` -- aggregate for sensitive
    classes (``credential_read`` / ``credential_mint`` /
    ``credential_write`` / ``credential_use`` / ``audit_query``), full for
    everything else.
    When ``"aggregate"`` or ``"full"`` is passed
    explicitly, the resolver (:func:`compute_effective_broadcast_detail`)
    has already decided the effective detail and this function just
    renders it. Callers that don't go through the resolver keep
    the ``detail=None`` default and the existing per-class behaviour.

    Forward-compatibility note: the return shape is a plain ``dict``
    rather than a typed model because the downstream
    :attr:`BroadcastEvent.payload` field is already ``dict[str, Any]``.
    Promoting either side to a structured model would require a
    coordinated change to all of T3 / T4 / T6 and is out of scope.
    """
    if detail is None:
        effective_detail: Literal["full", "aggregate"] = (
            "aggregate" if op_class in _SECRET_SHAPE_CLASSES else "full"
        )
    else:
        effective_detail = detail

    if effective_detail == "aggregate":
        if op_class == "audit_query":
            return {
                "op_class": op_class,
                "result_status": result_status,
                "row_count": _maybe_row_count(raw_params),
            }
        return {"op_class": op_class, "result_status": result_status}

    return {
        "op_class": op_class,
        "params": raw_params,
        "result_status": result_status,
    }


# ---------------------------------------------------------------------------
# Tier-1 defence-in-depth for full-detail broadcasts
# ---------------------------------------------------------------------------
#
# ``classify_op`` is allowlist-driven: whether a secret-bearing write op
# collapses to aggregate-only depends on a human having pinned it into
# :data:`_CREDENTIAL_WRITE_OPS` / :data:`_CREDENTIAL_MINT_OPS`. A newly
# ingested op, a mis-registered op, or a connector op added without a
# pin falls through to the ``write`` / ``other`` class and would ship
# its full request params to every co-tenant feed subscriber. The
# helpers below are the classification-independent second layer: the
# dispatch publisher runs every params dict through
# :func:`scrub_broadcast_params` before building the payload, and
# collapses the broadcast to aggregate-only whenever secret material
# is detected. The static classifier-coverage test
# (``tests/cross/test_broadcast_classifier_coverage.py``) is the companion
# CI layer that forces registered secret-bearing write ops to get
# pinned; this runtime layer covers everything the static sweep cannot
# see.

#: Name-tokens that mark a param key as secret-bearing wherever they
#: appear in the normalised (snake-cased) token list: ``password`` /
#: ``user_password`` / ``passphrase`` / ``kubeconfig`` are secret
#: material in any position. The plurals ``passwords`` and
#: ``passphrases`` are the same material as a list (a VPN session lists
#: its pre-shared keys as ``passphrases``). ``key`` alone is deliberately
#: NOT here (``ssh_public_key`` / ``label_key`` would over-match) --
#: key-ish names are covered by the pair combinations below.
_SECRET_NAME_TOKENS_ANYWHERE: Final[frozenset[str]] = frozenset(
    {
        "password",
        "passwords",
        "passwd",
        "pwd",
        "passphrase",
        "passphrases",
        "apikey",
        "kubeconfig",
    }
)

#: Name-tokens that mark a key as secret-bearing only in **final**
#: position. ``token`` / ``secret`` name the credential itself when
#: final (``token``, ``session_token``, ``client_secret``,
#: ``credentials``) but an *attribute or reference* of it when
#: followed by more tokens (``token_policies`` / ``token_ttl`` on the
#: Vault AppRole write surface, ``secret_name`` / ``secret_path`` as
#: k8s/Vault references) -- those carry no secret material and must
#: not collapse a vetted full-detail write broadcast to aggregate.
#: ``psk`` is the pre-shared key of an IPsec VPN session (``psk``,
#: ``ipsec_psk``); ``psk_length`` would be an attribute of it. The same
#: holds for the other words here: ``preshared`` (a pre-shared key),
#: ``pw`` (a short password word: ``DB_PW``, ``adminPw``), ``cookie`` (a
#: session cookie), ``otp`` / ``totp`` / ``hotp`` (a one-time code) and
#: ``pin``. Followed by more words they name a setting, not the value:
#: ``cookie_policy``, ``pw_length``, ``otp_enabled``, ``pin_count``. A word
#: that only holds these letters (``pinned``, ``opinion``) is another word.
_SECRET_NAME_TOKENS_FINAL: Final[frozenset[str]] = frozenset(
    {
        "secret",
        "secrets",
        "token",
        "credential",
        "credentials",
        "psk",
        "preshared",
        "pw",
        "cookie",
        "cookies",
        "otp",
        "totp",
        "hotp",
        "pin",
    }
)

#: A ``pin`` after one of these words is the fingerprint of a certificate
#: or a public key that a connection checks (``tls_ca_pin``, ``cert_pin``),
#: not a secret code. It stays readable, so the approver sees which
#: certificate a target trusts. A ``key`` before the ``pin`` counts only
#: after ``public`` or ``pub`` (``public_key_pin``): ``ssh_key_pin`` or
#: ``secret_key_pin`` is the PIN that guards a key, a secret.
_CERTIFICATE_PIN_WORDS: Final[frozenset[str]] = frozenset(
    {"ca", "cert", "certificate", "tls", "spki", "pubkey"}
)
_PUBLIC_KEY_WORDS: Final[frozenset[str]] = frozenset({"public", "pub"})

#: Endings of a last word that make it a password name: the environment
#: variables of database clients write the program and the word as one
#: (``PGPASSWORD``, ``SQLCMDPASSWORD``), and a name in capitals has no word
#: boundary (``DBPW``, ``ADMINPW``, ``SESSIONCOOKIE``). ``pwd`` is not
#: here: ``OLDPWD`` is a folder. ``pin`` is not here either: ``spin``
#: ends in it. ``passwd`` is here (``USERPASSWD``), but a word that ends
#: in ``nopasswd`` stays plain: ``NOPASSWD`` is the sudo option that needs
#: no password (:data:`_PLAIN_WORD_ENDINGS`).
_SECRET_WORD_ENDINGS: Final[tuple[str, ...]] = (
    "password",
    "passwords",
    "passwd",
    "passphrase",
    "pw",
    "cookie",
    "cookies",
)

#: Endings of a last word that keep it plain, although it ends in one of
#: :data:`_SECRET_WORD_ENDINGS`.
_PLAIN_WORD_ENDINGS: Final[tuple[str, ...]] = ("nopasswd",)

#: Whole names that hold a password with no secret word in them: the
#: password variable of the Redis command line client.
_SECRET_WHOLE_NAMES: Final[frozenset[str]] = frozenset({"rediscli_auth"})

#: Endings that make a name secret once its words are written as one:
#: ``client-key-data`` is the private key inside a kubeconfig. It counts
#: with words in front too (``users.0.user.client-key-data``,
#: ``kubeClientKeyData``). ``client-key`` alone is a file path in a
#: kubeconfig, and ``client-certificate-data`` is public; both stay.
_SECRET_JOINED_ENDINGS: Final[tuple[str, ...]] = ("clientkeydata",)

#: Adjacent token pairs that mark a key as secret-bearing when the
#: positional rules above don't (``api_key``, ``private_key``,
#: ``secret_id`` -- the Vault AppRole SecretID is secret material
#: even though ``secret`` is non-final there; ``license_key`` -- a
#: product licence is a credential a vendor file may show in clear, and
#: ``licenseKeys`` is a list of them (the vSphere licence source);
#: ``product_key`` -- the Windows product key of a vSphere guest
#: customization spec, the same kind of value).
_SECRET_NAME_TOKEN_PAIRS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("api", "key"),
        ("access", "key"),
        ("private", "key"),
        ("encryption", "key"),
        ("license", "key"),
        ("licence", "key"),
        ("license", "keys"),
        ("licence", "keys"),
        ("product", "key"),
        ("secret", "id"),
        ("secret", "value"),
        ("secret", "data"),
        ("pass", "phrase"),
        ("pass", "phrases"),
        ("shared", "secret"),
    }
)

#: Adjacent token pairs that mark a key as secret-bearing only when they
#: **end** the name. ``secret_key`` / ``sharedKey`` / ``pre_shared_key``
#: name the key itself: an OSPF or BGP authentication secret, the
#: pre-shared key of a VPN connection, the secret half of an access key
#: pair. Followed by more tokens the pair is a reference, not the
#: secret: the Kubernetes ``secret_key_ref`` names a Secret and a key in
#: it, and must stay a plain field. ``connection_string`` is a database or
#: service URL with its password in it (Azure's ``primaryConnectionString``);
#: ``connection_string_ref`` only names one.
_SECRET_NAME_FINAL_TOKEN_PAIRS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("secret", "key"),
        ("shared", "key"),
        ("preshared", "key"),
        ("pre", "shared"),
        ("connection", "string"),
        ("connection", "strings"),
        ("otp", "code"),
        ("pin", "code"),
    }
)

#: An SNMP community named by its access: ``read_community``,
#: ``rwCommunity``, ``trap_communities``. A bare ``community`` is a plain
#: word outside an SNMP place (:func:`is_snmp_community_key`).
_SNMP_COMMUNITY_PAIRS: Final[frozenset[tuple[str, str]]] = frozenset(
    (access, word)
    for access in ("read", "write", "ro", "rw", "readonly", "readwrite", "only", "trap")
    for word in ("community", "communities")
)

#: Adjacent token pairs that name a device or protocol key: an SNMP
#: authentication or privacy key, an SNMP community, a TACACS+ or RADIUS
#: shared key, an HMAC or signing key. Like the pairs above they mark a
#: secret when they end the name (``auth_key``, ``snmpAuthKey``), not when
#: more words follow (``auth_key_id``). A last word ``ref`` does not count
#: as more words here: ``auth_key_ref`` is hidden too.
_SECRET_KEY_FINAL_TOKEN_PAIRS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("authentication", "key"),
        ("privacy", "key"),
        ("store", "key"),
        ("application", "key"),
        ("snmp", "community"),
        ("community", "string"),
        ("community", "strings"),
        *_SNMP_COMMUNITY_PAIRS,
        ("auth", "key"),
        ("priv", "key"),
        ("tacacs", "key"),
        ("radius", "key"),
        ("hmac", "key"),
        ("signing", "key"),
    }
)

#: Names that end in a key word but are plain identifiers, never secrets,
#: written as snake_case. A name here is not hidden, whatever the rules
#: above say. The check runs first, so a later rule cannot hide one by
#: accident.
_PLAIN_KEY_NAMES: Final[frozenset[str]] = frozenset(
    {"primary_key", "partition_key", "sort_key", "key_id", "public_key"}
)

#: Each pair written as one word, for a name in capitals (``AUTHKEY``,
#: ``LICENSEKEY``): the camelCase split has no boundary to find there.
#: A final-position pair counts as the last word only.
_SECRET_NAME_PAIRS_AS_WORD: Final[frozenset[str]] = frozenset(
    first + second for first, second in _SECRET_NAME_TOKEN_PAIRS
)
_SECRET_NAME_FINAL_PAIRS_AS_WORD: Final[frozenset[str]] = frozenset(
    first + second for first, second in _SECRET_NAME_FINAL_TOKEN_PAIRS
)
_SECRET_KEY_FINAL_PAIRS_AS_WORD: Final[frozenset[str]] = frozenset(
    first + second for first, second in _SECRET_KEY_FINAL_TOKEN_PAIRS
)

#: The last word of a reference (``auth_key_ref``): see
#: :data:`_SECRET_KEY_FINAL_TOKEN_PAIRS`.
_REFERENCE_WORD: Final[str] = "ref"

#: Replacement value for a secret-named param. Mirrors the Tier-1
#: engine's ``[REDACTED:<pattern>]`` shape so feed consumers see one
#: consistent redaction vocabulary.
_REDACTED_PARAM: Final[str] = "[REDACTED:param_name]"

#: The marker that replaces a hidden param value in a stored request.
HIDDEN_PARAM_MARKER: Final[str] = _REDACTED_PARAM

_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _is_secret_param_name(name: str) -> bool:
    """True when *name* is a secret-shaped param/field name.

    Normalises camelCase and kebab-case to snake_case tokens, then
    checks single tokens and adjacent pairs. The name is also checked
    once without the camelCase split, so an odd-cased whole word still
    matches as one token. A name whose last word names the secret after
    a copy word (``secret_old``, ``token_1``) counts too
    (:func:`name_ends_in_secret_word`). Shared by the runtime scrub below
    and the classifier-coverage test's parameter-schema sweep so both
    layers agree on what "secret-bearing" means.
    """
    flat = name.replace("-", "_").replace(".", "_")
    split = _CAMEL_BOUNDARY.sub("_", flat).lower()
    if split in _PLAIN_KEY_NAMES:
        return False
    return (
        _tokens_are_secret(split)
        or _tokens_are_secret(flat.lower())
        or name_ends_in_secret_word(name)
    )


def _tokens_are_secret(normalised: str) -> bool:
    """Apply the token rules to an already-normalised snake_case name."""
    tokens = [token for token in normalised.split("_") if token]
    if not tokens:
        return False
    if any(token in _SECRET_NAME_TOKENS_ANYWHERE for token in tokens):
        return True
    if (
        tokens[-1] in _SECRET_NAME_TOKENS_FINAL
        or (
            tokens[-1].endswith(_SECRET_WORD_ENDINGS)
            and not tokens[-1].endswith(_PLAIN_WORD_ENDINGS)
        )
    ) and not _is_certificate_pin(tokens):
        return True
    if normalised in _SECRET_WHOLE_NAMES or "".join(tokens).endswith(_SECRET_JOINED_ENDINGS):
        return True
    if tuple(tokens[-2:]) in _SECRET_NAME_FINAL_TOKEN_PAIRS:
        return True
    if tokens[-1] in _SECRET_NAME_FINAL_PAIRS_AS_WORD:
        return True
    key_tokens = tokens[:-1] if len(tokens) > 1 and tokens[-1] == _REFERENCE_WORD else tokens
    if tuple(key_tokens[-2:]) in _SECRET_KEY_FINAL_TOKEN_PAIRS:
        return True
    if key_tokens[-1] in _SECRET_KEY_FINAL_PAIRS_AS_WORD:
        return True
    if any(token in _SECRET_NAME_PAIRS_AS_WORD for token in tokens):
        return True
    return any(pair in _SECRET_NAME_TOKEN_PAIRS for pair in itertools.pairwise(tokens))


def _is_certificate_pin(tokens: list[str]) -> bool:
    """True for a name that ends in ``pin`` after a certificate word (``tls_ca_pin``)."""
    if len(tokens) < 2 or tokens[-1] != "pin":
        return False
    if tokens[-2] == "key":
        return len(tokens) > 2 and tokens[-3] in _PUBLIC_KEY_WORDS
    return tokens[-2] in _CERTIFICATE_PIN_WORDS


def is_secret_param_name(name: str) -> bool:
    """Public entry to :func:`_is_secret_param_name`.

    The approval-park params echo
    (:func:`~meho_backplane.operations._preview._redact_echoed_params`)
    uses it to decide which param values to mask, so the echo and the
    broadcast scrub cannot disagree on what a secret-named param is.
    """
    return _is_secret_param_name(name)


#: Every pair, in any position: the lowercased check below matches more
#: names than the exact rule, never fewer, so a final-only pair counts
#: anywhere there.
_SECRET_NAME_TOKEN_PAIRS_LOOSE: Final[frozenset[tuple[str, str]]] = (
    _SECRET_NAME_TOKEN_PAIRS | _SECRET_NAME_FINAL_TOKEN_PAIRS | _SECRET_KEY_FINAL_TOKEN_PAIRS
)


def is_secret_name_value_pair(
    node: Mapping[Any, Any], *, plain_names: frozenset[str] = frozenset()
) -> bool:
    """True when *node* is a name/value pair whose ``name`` is a secret name.

    A vendor often lists the fields of an object as pairs,
    ``[{"name": "USER", "value": "root"}, {"name": "PASSWORD", "value": "..."}]``,
    so the secret sits under the key ``value`` and the key-name rule
    alone would keep it. Every walk that hides secret-named values asks
    this before it looks at the keys of a mapping, and then hides the
    ``value`` of such a pair as it hides the value of a secret-named key.
    A name in *plain_names* is a field the operation declared as plain,
    so its pair keeps the value. A pair without a ``value`` key has
    nothing to hide.
    """
    name = node.get("name")
    return (
        "value" in node
        and isinstance(name, str)
        and name not in plain_names
        and is_secret_pair_name(name)
    )


def is_secret_pair_name(name: str) -> bool:
    """True when a name/value pair named *name* holds a secret value.

    The name rule, and also a bare ``community``: a vendor that lists its
    settings as name/value pairs gives the pair no SNMP sibling to check,
    and a setting named ``community`` there is the SNMP community string.
    The text scrub asks this for the pairs it finds in text.
    """
    return _is_secret_param_name(name) or name.lower() == "community"


def has_snmp_word(name: Any) -> bool:
    """True when the field name *name* has a word that starts with ``snmp``.

    ``snmp``, ``snmp_version``, ``snmpv3_user``, ``SnmpPort`` and
    ``snmpCommunities`` all count.
    """
    if not isinstance(name, str):
        return False
    words = _CAMEL_BOUNDARY.sub("_", name).lower().replace("-", "_").replace(".", "_")
    return any(word.startswith("snmp") for word in words.split("_"))


def is_snmp_community_key(node: Mapping[Any, Any], key: Any, *, in_snmp: bool = False) -> bool:
    """True when *key* is a bare ``community`` in an SNMP place.

    An SNMP community string is a shared password, but ``community`` alone
    is also a plain word elsewhere (a social group). So it is hidden only
    in an SNMP place: when a sibling name in *node* has an SNMP word
    (:func:`has_snmp_word`: ``snmp_version``, ``SnmpPort``), or when
    *in_snmp* is true. A walk sets *in_snmp* for everything under a key
    with an SNMP word: ``{"snmp": {"community": ...}}``, and each object
    of ``{"snmpCommunities": [{"community": ...}]}``.
    ``snmp_community`` needs no place: the name rule hides it. Every walk
    that hides secret-named values asks this next to the name rule.
    """
    if not (isinstance(key, str) and key.lower() == "community"):
        return False
    return in_snmp or any(has_snmp_word(other) for other in node)


#: Each adjacent pair written as one word, for a name whose case is lost.
_SECRET_NAME_PAIRS_JOINED: Final[frozenset[str]] = frozenset(
    first + second for first, second in _SECRET_NAME_TOKEN_PAIRS_LOOSE
)


def is_secret_param_name_lowercased(name: str) -> bool:
    """True when *name* can be a secret-shaped name once its case is lost.

    An HTML parser lowercases element and attribute names, so
    ``licenseKey`` arrives as ``licensekey`` and the camelCase boundary
    that :func:`is_secret_param_name` splits on is gone. This check asks
    whether any placement of such boundaries makes the name secret: a
    token that contains a secret word anywhere, a last token that ends in
    a final-position word, or two pair words that touch, inside one
    token or across two. It matches more names than the exact rule
    (``passwordless`` counts); that replaces a value more, never less.
    """
    flat = name.replace("-", "_").replace(".", "_").lower()
    tokens = [token for token in flat.split("_") if token]
    if not tokens:
        return False
    if flat in _SECRET_WHOLE_NAMES or "".join(tokens).endswith(_SECRET_JOINED_ENDINGS):
        return True
    if any(word in token for token in tokens for word in _SECRET_NAME_TOKENS_ANYWHERE):
        return True
    if any(tokens[-1].endswith(word) for word in _SECRET_NAME_TOKENS_FINAL):
        return True
    if any(pair in token for token in tokens for pair in _SECRET_NAME_PAIRS_JOINED):
        return True
    return any(
        left.endswith(first) and right.startswith(second)
        for left, right in itertools.pairwise(tokens)
        for first, second in _SECRET_NAME_TOKEN_PAIRS_LOOSE
    )


def _scrub_secret_named_keys(
    node: Any,
    *,
    hide_numbers: bool = False,
    plain_names: frozenset[str] = frozenset(),
    in_snmp: bool = False,
    numbers_need_secret_word: bool = False,
) -> tuple[Any, bool]:
    """Replace values of secret-named keys; report whether any were found.

    The Tier-1 engine matches *labelled* secret shapes inside string
    leaves (``password=...``, ``Bearer ...``); a dict entry like
    ``{"password": "hunter2"}`` carries no label in the leaf itself, so
    the engine alone would pass it through verbatim. This walk is the
    key-name-aware complement: any mapping entry whose key is
    secret-shaped has its whole value subtree replaced (a nested value
    under a ``credentials`` key is secret material regardless of its
    inner structure). The ``value`` of a name/value pair whose ``name`` is
    secret-shaped (:func:`is_secret_name_value_pair`) is replaced the same
    way.

    Bare scalars (bool / int / float / ``None``) under a secret-shaped
    key pass through unflagged: secret material is a string or a blob,
    never ``bind_secret_id=true`` or ``secret_id_ttl=3600`` -- the
    Vault AppRole config attributes that would otherwise collapse a
    vetted full-detail write broadcast to aggregate on every dispatch.
    With *hide_numbers* a number under a secret-shaped key is replaced
    too (a PIN or a password stored as a number); booleans and ``None``
    still pass through. A key in *plain_names* keeps its whole value, at
    every depth, although its name is secret-shaped: an operation declared
    that the field holds no secret (a date, a count, a policy, a file's
    mode; :func:`meho_backplane.operations.register_plain_fields`).
    *in_snmp* says *node* sits under a key with an SNMP word, so a bare
    ``community`` in it is hidden (:func:`is_snmp_community_key`). With
    *numbers_need_secret_word*, *hide_numbers* hides a number only under a
    name whose last word names the secret itself (``password``,
    ``api_key``), not a setting of it (``password_max_age_days``)
    (:func:`name_ends_in_secret_word`).
    """
    if isinstance(node, Mapping):
        found = False
        scrubbed: dict[str, Any] = {}
        hide_pair_value = is_secret_name_value_pair(node, plain_names=plain_names)
        for key, value in node.items():
            name = str(key)
            if name in plain_names:
                scrubbed[name] = value
                continue
            secret_named = (
                _is_secret_param_name(name)
                or is_snmp_community_key(node, name, in_snmp=in_snmp)
                or (hide_pair_value and name == "value")
            )
            # The value of a name/value pair takes the pair's own name.
            word_name = str(node["name"]) if hide_pair_value and name == "value" else name
            hide_number = hide_numbers and (
                not numbers_need_secret_word or number_name_is_secret(word_name)
            )
            if secret_named and _is_secret_value(value, hide_number):
                scrubbed[name] = _REDACTED_PARAM
                found = True
                continue
            child, child_found = _scrub_secret_named_keys(
                value,
                hide_numbers=hide_numbers,
                plain_names=plain_names,
                in_snmp=in_snmp or has_snmp_word(name),
                numbers_need_secret_word=numbers_need_secret_word,
            )
            scrubbed[name] = child
            found = found or child_found
        return scrubbed, found
    if isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
        items: list[Any] = []
        found = False
        for item in node:
            child, child_found = _scrub_secret_named_keys(
                item,
                hide_numbers=hide_numbers,
                plain_names=plain_names,
                in_snmp=in_snmp,
                numbers_need_secret_word=numbers_need_secret_word,
            )
            items.append(child)
            found = found or child_found
        return items, found
    return node, False


def number_name_is_secret(name: str) -> bool:
    """True when a number under the secret-shaped name *name* is a secret.

    Ask it only for a name the walk already marks as secret (by the name
    rule, as a bare ``community`` in an SNMP place, or as the name of a
    name/value pair). ``community`` there is the SNMP community string.
    Every other name counts when its last word names the secret
    (:func:`name_ends_in_secret_word`). The card echo of a waiting call and
    the stored params of a waiting call use this one rule.
    """
    return name.lower() == "community" or name_ends_in_secret_word(name)


def name_ends_in_secret_word(name: str) -> bool:
    """True when the last word of *name* names a secret itself.

    ``password``, ``admin_password``, ``client_secret`` and ``api_key``
    end in such a word. ``password_max_age_days`` and
    ``password_length`` name a setting of a secret: their last word is a
    plain word. A last word that only marks another copy of the same
    secret (``password_confirm``, ``password_new``, ``password_1``) is
    skipped first (:data:`_COPY_WORDS`). Uses the word rules of
    :func:`_is_secret_param_name`.
    """
    flat = name.replace("-", "_").replace(".", "_")
    split = _CAMEL_BOUNDARY.sub("_", flat).lower()
    if split in _PLAIN_KEY_NAMES:
        return False
    return any(_last_words_are_secret(form) for form in (split, flat.lower()))


#: Last words that name another copy of the secret before them, not a
#: setting of it: ``password_confirm``, ``password_repeat``,
#: ``secret_old``. A word with no letter from ``a`` to ``z`` (``password_1``)
#: counts too: no word of the lists above is such a word.
_COPY_WORDS: Final[frozenset[str]] = frozenset(
    {"confirm", "confirmation", "repeat", "again", "verify", "new", "old", "current"}
)

_ASCII_LETTER: Final[re.Pattern[str]] = re.compile("[a-z]")


def _last_words_are_secret(normalised: str) -> bool:
    """Apply the word rules to the last word, and to the last two words as a pair."""
    tokens = [token for token in normalised.split("_") if token]
    while len(tokens) > 1 and (tokens[-1] in _COPY_WORDS or not _ASCII_LETTER.search(tokens[-1])):
        tokens.pop()
    if not tokens:
        return False
    if _tokens_are_secret(tokens[-1]) and not _is_certificate_pin(tokens):
        return True
    # The pin of a private key: the name is a secret by its key pair
    # (``private_key_pin``), so a number under it is the secret too.
    if _is_certificate_pin(tokens) and _tokens_are_secret("_".join(tokens)):
        return True
    return tuple(tokens[-2:]) in _SECRET_NAME_TOKEN_PAIRS_LOOSE


def _is_secret_value(value: Any, hide_numbers: bool) -> bool:
    """True when *value* under a secret-shaped key is replaced."""
    if isinstance(value, (str, Mapping, Sequence)):
        return True
    return hide_numbers and isinstance(value, (int, float)) and not isinstance(value, bool)


def scrub_secret_named_values(
    node: Any,
    *,
    hide_numbers: bool = False,
    plain_names: frozenset[str] = frozenset(),
    numbers_need_secret_word: bool = False,
) -> tuple[Any, bool]:
    """Key-name-aware secret scrub for a caller-bound dispatch response.

    Public entry to :func:`_scrub_secret_named_keys` (the same walk the
    broadcast params scrub uses). Returns ``(scrubbed, secret_detected)``:
    every mapping entry whose key is secret-shaped (``password``,
    ``client_secret``, ``sessionToken``, ...) has its value subtree
    replaced with :data:`_REDACTED_PARAM`.

    The connector-boundary redaction engine (``_dispatch/redact_answer.py``)
    matches only *labelled* secret shapes inside string leaves, so a
    ``credential_read`` response like ``{"data": {"password": "..."}}``
    passes through it verbatim. The dispatcher runs this scrub on the
    caller-bound answer of every operation by default so the raw value
    never reaches the ``call_operation`` caller / agent transcript;
    ``params.reveal_secret=true`` from a person or a service principal
    opts out. The audit row stores a keyed fingerprint in place of each
    value this scrub hides (:mod:`meho_backplane.operations._secret_values`).
    Unlike :func:`scrub_broadcast_params` this does **not** run the Tier-1
    engine pass -- the boundary middleware already applied it to the
    response, so this layer is only the structured-dict key-name
    complement. *hide_numbers* also replaces a number under a secret-shaped
    key; the dispatch answer and the stored audit copy use it, the params
    hash and the broadcast params scrub do not. *plain_names* are the
    fields the operation declared as plain; they keep their value.
    With *numbers_need_secret_word* a number is hidden only under a name
    whose last word names the secret (:func:`name_ends_in_secret_word`).
    """
    return _scrub_secret_named_keys(
        node,
        hide_numbers=hide_numbers,
        plain_names=plain_names,
        numbers_need_secret_word=numbers_need_secret_word,
    )


def holds_hidden_param_values(node: Any) -> bool:
    """True when a value in *node* is the marker :func:`scrub_secret_named_values` writes.

    The approval queue uses it for one field of the log line it writes
    when stored params do not match the approved hash.
    """
    if isinstance(node, str):
        return node == _REDACTED_PARAM
    if isinstance(node, Mapping):
        return any(holds_hidden_param_values(value) for value in node.values())
    if isinstance(node, Sequence) and not isinstance(node, (bytes, bytearray)):
        return any(holds_hidden_param_values(item) for item in node)
    return False


def scrub_broadcast_params(params: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Tier-1-scrub a broadcast params dict; report secret detection.

    Returns ``(scrubbed_params, secret_detected)``. Two passes:

    1. Key-name scrub (:func:`_scrub_secret_named_keys`) -- replaces the
       value of every secret-named key (``password``, ``client_secret``,
       ``sessionToken``, ...).
    2. Tier-1 engine pass with the packaged default policy -- catches
       labelled secret shapes embedded in string values (``Bearer ...``,
       ``api_key=...``, ``Authorization:`` header dumps). The policy is
       pinned via :func:`~meho_backplane.redaction.resolver.get_default_policy`,
       deliberately bypassing the resolver's override table: an
       operator-registered shadow-mode or narrowed policy must not
       silently disable the broadcast floor.

    ``secret_detected`` is ``True`` when either pass found secret
    material; the dispatch publisher uses it to collapse the broadcast
    to aggregate-only, so a mis/unclassified secret-bearing op never
    ships even a redacted-shape params dict. Fail-closed: any exception
    reports ``({}, True)`` -- on this fail-open publish path an
    unredacted fallback would be the leak.
    """
    try:
        scrubbed, found = _scrub_secret_named_keys(params)
        result = redact(scrubbed, get_default_policy())
        found = found or bool(result.manifest)
        redacted = result.redacted
        if not isinstance(redacted, dict):
            return {}, True
        return redacted, found
    except Exception:  # fail-closed: never leak, never raise on the publish path
        return {}, True
