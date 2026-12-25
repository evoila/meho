# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Limit settings: rate limits, concurrency caps, and the size limits of
results.

Part of :class:`meho_backplane.settings.Settings`.
"""

import os
from typing import Any, Final

from pydantic import BaseModel, Field

from meho_backplane._settings._env import (
    env_kwargs,
)

#: Code defaults for the three per-request limits (#7366). Shared by
#: :class:`LimitSettings` fields and :func:`limit_env` so they cannot drift.
DEFAULT_DISPATCH_RATE_LIMIT_PER_MINUTE: Final[int] = 600
DEFAULT_DISPATCH_MAX_CONCURRENT_OPS: Final[int] = 16
DEFAULT_MCP_SESSION_START_LIMIT_PER_MINUTE: Final[int] = 60


def _int_env_or_default(name: str, default: int) -> int:
    """Read an integer env var, falling back to *default* when unset or blank."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


class LimitSettings(BaseModel):
    """Limit settings.

    Attributes
    ----------
    broadcast_announce_rate_per_minute:
        Per-``(tenant, principal)`` fixed-window cap on
        ``meho_broadcast_announce`` writes, enforced before the publish
        (G6.5-T6 #2546). Protects the count-trimmed tenant stream
        (``BROADCAST_MAXLEN`` = 10000) from a single looping principal
        evicting the whole tenant's coordination window. Default 10 per
        60 s window; ``0`` disables the limit entirely (no Valkey
        round-trip on the announce hot path). Over-limit announces are
        rejected with a typed JSON-RPC error naming the window — the
        fail-loud announce contract is preserved (no silent drop).
    result_query_executor_workers:
        Size of the dedicated worker pool that runs ``result_query`` work,
        and of the process-wide gate both result reads (paging and query)
        must pass before the store is read (#3640). The gate does not queue:
        when every slot is busy a read is refused with a recoverable
        "capacity" error. Default 4. Env ``RESULT_QUERY_EXECUTOR_WORKERS``.
    result_query_tenant_concurrency:
        Most result reads one tenant may run at the same time in this
        process (#3640). Only binds when it is lower than
        ``result_query_executor_workers``. Default 4. Env
        ``RESULT_QUERY_TENANT_CONCURRENCY``.
    result_query_rate_per_minute:
        Per-``(tenant, principal)`` fixed-window cap on result reads, shared
        by paging and query and checked before the store is read (#3640).
        ``0`` (the default) turns the check off, with no Valkey round-trip.
        Env ``RESULT_QUERY_RATE_PER_MINUTE``.
    composite_max_depth:
        Hard cap on the recursion depth a composite operation
        (``source_kind='composite'``) may reach via successive
        ``dispatch_child(...)`` calls. Composite handlers orchestrate
        multi-step flows (e.g. vSphere VM provisioning ~5 atomic
        calls) and may legitimately nest a composite inside another
        composite, but unbounded recursion is a foot-gun: a handler
        that accidentally re-dispatches itself would spin forever
        and exhaust the audit-log + DB-pool capacity before failing.
        Default 8 -- four levels above any realistic v0.2 composite
        depth (sequential vSphere VM creation is depth-1, an
        operator-authored composite of composites is depth-2; 8
        gives 4x headroom for legitimate use while catching the
        runaway pattern in seconds rather than minutes). Operators
        whose connectors need deeper composition override via the
        ``COMPOSITE_MAX_DEPTH`` env var. Read once per
        ``dispatch_child`` call -- no caching beyond
        :func:`get_settings`'s :func:`lru_cache`.
    """

    broadcast_announce_rate_per_minute: int = Field(default=10, ge=0)
    #: Default per-source fixed-window cap for the inbound event-ingest
    #: endpoint (#2881), keyed ``meho:ratelimit:ingest:{tenant}:{source}``
    #: on the same Valkey the broadcast limiter uses. A well-behaved
    #: webhook sender retries on the ``429`` this produces. ``0`` disables
    #: the limit entirely (no Valkey round-trip on the ingest hot path);
    #: a source may override the cap per-source via
    #: ``event_source.extras["rate_per_minute"]``.
    events_ingest_rate_per_minute: int = Field(default=60, ge=0)
    #: Requests per minute that one source address may send to the open
    #: runner enrollment route (``POST /api/v1/runner-principals/enroll``).
    #: The counter is on the same Valkey as the limits above. Over the limit
    #: the route answers 429. ``0`` disables the limit.
    runner_enroll_rate_per_minute: int = Field(default=60, ge=0)
    #: #3500 -- per-principal dispatch rate limit (requests per minute).
    #: Applied on the shared dispatch path (``call_operation`` /
    #: ``search_operations`` / ``preview_operation`` / ``result_query``,
    #: on CLI, MCP and the REST dispatch route alike), keyed
    #: ``meho:ratelimit:dispatch:{tenant}:{principal}`` on the broadcast
    #: Valkey. Defaults to ``600``; ``0`` disables the limit entirely (no
    #: Valkey round-trip). Set via ``DISPATCH_RATE_LIMIT_PER_MINUTE``.
    dispatch_rate_limit_per_minute: int = Field(
        default=DEFAULT_DISPATCH_RATE_LIMIT_PER_MINUTE, ge=0
    )
    #: #3500 -- per-tenant overrides for ``dispatch_rate_limit_per_minute``.
    #: CSV of ``<tenant-uuid>=<int>`` pairs (case-insensitive UUID,
    #: whitespace ignored); a tenant absent from the map uses the global
    #: default. Lets a shared instance hold an untrusted-visitor tenant to
    #: a tight cap while production tenants keep headroom. Set via
    #: ``DISPATCH_RATE_LIMIT_PER_MINUTE_OVERRIDES``.
    dispatch_rate_limit_per_minute_overrides: str = ""
    #: #3500 -- per-principal cap on concurrent in-flight top-level
    #: dispatches, keyed ``meho:concurrency:dispatch:{tenant}:{principal}``.
    #: Defaults to ``16``; ``0`` disables the cap. Set via
    #: ``DISPATCH_MAX_CONCURRENT_OPS``.
    dispatch_max_concurrent_ops: int = Field(default=DEFAULT_DISPATCH_MAX_CONCURRENT_OPS, ge=0)
    #: #3500 -- per-tenant overrides for ``dispatch_max_concurrent_ops``
    #: (same ``<tenant-uuid>=<int>`` CSV shape). Set via
    #: ``DISPATCH_MAX_CONCURRENT_OPS_OVERRIDES``.
    dispatch_max_concurrent_ops_overrides: str = ""
    #: #3500 -- safety TTL (seconds) armed on a concurrency slot so a slot
    #: leaked by a crashed worker self-heals rather than wedging a
    #: principal forever. The normal path releases the slot when the op
    #: finishes; this only bounds the crash case, so it is set generously
    #: (an hour) to avoid expiring a genuinely long-running op's slot
    #: early. Set via ``DISPATCH_CONCURRENCY_SLOT_TTL_SECONDS``.
    dispatch_concurrency_slot_ttl_seconds: int = Field(default=3600, gt=0)
    #: #3500 -- per-tenant cap on new MCP sessions per minute. MEHO holds
    #: no session store, so this bounds ``initialize`` handshakes per
    #: window (each is one new session) -- the cheap, deterministic proxy
    #: for a "concurrent sessions" cap. Defaults to ``60``; ``0`` disables it.
    #: Set via ``MCP_SESSION_START_LIMIT_PER_MINUTE``.
    mcp_session_start_limit_per_minute: int = Field(
        default=DEFAULT_MCP_SESSION_START_LIMIT_PER_MINUTE, ge=0
    )
    #: #3500 -- per-tenant overrides for
    #: ``mcp_session_start_limit_per_minute`` (same ``<tenant-uuid>=<int>``
    #: CSV shape). Set via ``MCP_SESSION_START_LIMIT_PER_MINUTE_OVERRIDES``.
    mcp_session_start_limit_per_minute_overrides: str = ""
    #: Byte cap on every HTTP request body, enforced by
    #: :class:`meho_backplane.request_body_limit.RequestBodyLimitMiddleware`
    #: with a ``413`` answer. Sits above the largest body MEHO accepts on
    #: purpose (the 20 MiB inline spec of the connector ingest route);
    #: routes with a tighter cap of their own keep it. Set via
    #: ``HTTP_MAX_REQUEST_BODY_BYTES``.
    http_max_request_body_bytes: int = Field(default=32 * 1024 * 1024, ge=1024)
    #: Look-back window (minutes) for the dispatch-time target-activity
    #: advisory (#2550, #3762). A write-class dispatch on a target where
    #: another agent holds an active claim, whose newest step is inside
    #: this window, carries a compact ``extras["target_activity_advisory"]``
    #: on its response. ``0`` disables the feature entirely (no archive
    #: read on any dispatch).
    dispatch_activity_advisory_window_minutes: int = Field(default=30, ge=0)
    #: Dedupe window (minutes) for the dispatch-time checks-alert
    #: advisory (#2718). A successful dispatch by a caller whose tenant
    #: has a Dashboard with a ``degraded``/``critical``
    #: ``last_rollup_state`` memo carries a compact
    #: ``extras["checks_alert_advisory"]`` once per (caller, dashboard,
    #: state) window. ``0`` disables the feature entirely (no DB read on
    #: any dispatch).
    checks_alert_advisory_window_minutes: int = Field(default=30, ge=0)
    #: Dedupe window (minutes) for the dispatch-time reflex advisory
    #: (#3133). A successful MCP-session dispatch that trips a coordination
    #: heuristic (no prior ``meho_broadcast_recent`` this session, or a
    #: write-class op with no active announce claim) carries a compact
    #: ``extras["reflex_advisory"]`` one-liner, once per (session,
    #: heuristic) window via a Valkey ``SET NX EX``. ``0`` disables the
    #: feature entirely (no session resolution or I/O on any dispatch).
    reflex_advisory_window_minutes: int = Field(default=30, ge=0)
    #: Flap-suppression window (minutes) for Dashboard transition email
    #: (#2732). The first crossing into a non-green state mails; repeat
    #: crossings into the *same* state inside the window are suppressed
    #: (Valkey ``SET NX EX`` per (tenant, dashboard, state)). A different
    #: state mails immediately, and a recovery both mails and resets the
    #: Dashboard's windows. ``0`` disables suppression entirely (one mail
    #: per claimed edge, the pre-#2732 behaviour) and short-circuits
    #: before any Valkey call.
    checks_notify_suppression_window_minutes: int = Field(default=30, ge=0)
    result_handle_max_record_bytes: int = Field(default=16777216, gt=0)
    # Bounds captured-JSON catalog work before the reducer serializes or
    # profiles a detected collection. These are deliberately separate from
    # transport/decompression and lazy result-query output limits.
    result_reduction_max_decoded_bytes: int = Field(default=67108864, gt=0)
    result_reduction_max_depth: int = Field(default=64, gt=0)
    result_reduction_max_nodes: int = Field(default=2000000, gt=0)
    # #3366 -- bounds on the ``result_query`` structured query surface. These
    # are the query interface's own resource ceilings; it inherits neither the
    # spill row cap above nor the reducer's hardcoded TTL.
    # Query-domain shaping budget (rows only, checked before encoding).
    # #3640 -- admission for the two result-read paths.
    result_query_executor_workers: int = Field(default=4, gt=0)
    result_query_tenant_concurrency: int = Field(default=4, gt=0)
    result_query_rate_per_minute: int = Field(default=0, ge=0)
    # #3641 -- terminal wire ceilings, measured after encoding on the MCP
    # wire (text block + structuredContent). Generous defaults; a benchmark
    # may tune them.
    composite_max_depth: int = Field(default=8, gt=0)


def limit_env() -> dict[str, Any]:
    """Read the fields of :class:`LimitSettings` from the environment."""
    return env_kwargs(
        broadcast_announce_rate_per_minute=int(
            os.environ.get("BROADCAST_ANNOUNCE_RATE_PER_MINUTE", "10"),
        ),
        events_ingest_rate_per_minute=int(
            os.environ.get("EVENTS_INGEST_RATE_PER_MINUTE", "60"),
        ),
        runner_enroll_rate_per_minute=int(
            os.environ.get("RUNNER_ENROLL_RATE_PER_MINUTE", "60"),
        ),
        dispatch_rate_limit_per_minute=_int_env_or_default(
            "DISPATCH_RATE_LIMIT_PER_MINUTE",
            DEFAULT_DISPATCH_RATE_LIMIT_PER_MINUTE,
        ),
        dispatch_rate_limit_per_minute_overrides=os.environ.get(
            "DISPATCH_RATE_LIMIT_PER_MINUTE_OVERRIDES",
            "",
        ).strip(),
        dispatch_max_concurrent_ops=_int_env_or_default(
            "DISPATCH_MAX_CONCURRENT_OPS",
            DEFAULT_DISPATCH_MAX_CONCURRENT_OPS,
        ),
        dispatch_max_concurrent_ops_overrides=os.environ.get(
            "DISPATCH_MAX_CONCURRENT_OPS_OVERRIDES",
            "",
        ).strip(),
        dispatch_concurrency_slot_ttl_seconds=int(
            os.environ.get("DISPATCH_CONCURRENCY_SLOT_TTL_SECONDS", "3600"),
        ),
        mcp_session_start_limit_per_minute=_int_env_or_default(
            "MCP_SESSION_START_LIMIT_PER_MINUTE",
            DEFAULT_MCP_SESSION_START_LIMIT_PER_MINUTE,
        ),
        mcp_session_start_limit_per_minute_overrides=os.environ.get(
            "MCP_SESSION_START_LIMIT_PER_MINUTE_OVERRIDES",
            "",
        ).strip(),
        http_max_request_body_bytes=int(
            os.environ.get("HTTP_MAX_REQUEST_BODY_BYTES", str(32 * 1024 * 1024)),
        ),
        dispatch_activity_advisory_window_minutes=int(
            os.environ.get("DISPATCH_ACTIVITY_ADVISORY_WINDOW_MINUTES", "30"),
        ),
        checks_alert_advisory_window_minutes=int(
            os.environ.get("CHECKS_ALERT_ADVISORY_WINDOW_MINUTES", "30"),
        ),
        reflex_advisory_window_minutes=int(
            os.environ.get("REFLEX_ADVISORY_WINDOW_MINUTES", "30"),
        ),
        checks_notify_suppression_window_minutes=int(
            os.environ.get("CHECKS_NOTIFY_SUPPRESSION_WINDOW_MINUTES", "30"),
        ),
        result_handle_max_record_bytes=int(
            os.environ.get("RESULT_HANDLE_MAX_RECORD_BYTES", "16777216"),
        ),
        result_reduction_max_decoded_bytes=int(
            os.environ.get("RESULT_REDUCTION_MAX_DECODED_BYTES", "67108864"),
        ),
        result_reduction_max_depth=int(
            os.environ.get("RESULT_REDUCTION_MAX_DEPTH", "64"),
        ),
        result_reduction_max_nodes=int(
            os.environ.get("RESULT_REDUCTION_MAX_NODES", "2000000"),
        ),
        result_query_executor_workers=int(
            os.environ.get("RESULT_QUERY_EXECUTOR_WORKERS", "4"),
        ),
        result_query_tenant_concurrency=int(
            os.environ.get("RESULT_QUERY_TENANT_CONCURRENCY", "4"),
        ),
        result_query_rate_per_minute=int(
            os.environ.get("RESULT_QUERY_RATE_PER_MINUTE", "0"),
        ),
        composite_max_depth=int(
            os.environ.get("COMPOSITE_MAX_DEPTH", "8"),
        ),
    )
