# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Regression pin: a large-spec **non-dry-run** ingest keeps the event loop responsive.

At v0.8.0 the ``dry_run=false`` ingest of a real-world OpenAPI spec (the
canonical signal: 7.5 MB / 1275 typed ops) ran the parse + DB-commit +
LLM-grouping passes synchronously on the request thread. It starved the
kubelet liveness probe for ~30 s and the pod was graceful-killed
mid-ingest (exitCode 0 / reason "Completed" — not OOM). The documented
remediation for a missing L2 composite pointed operators *at* that
command, so every affected composite became a dead-end.

The crash mechanics were fixed on main incrementally:

* the route hands the pipeline off the request thread via
  ``asyncio.create_task`` and returns ``202`` + a job handle
  (#2275 / PR #2317);
* the synchronous parse + proto-build run inside ``asyncio.to_thread``
  (``operations/ingest/pipeline.py`` ``_parse_spec``);
* YAML uses ``CSafeLoader``.

What was never pinned end-to-end is the *event-loop responsiveness* of a
**non-dry-run** ingest of the 1275-op class — specifically that the
DB-commit pass yields (it awaits per-op, one commit per spec) rather than
blocking the loop for the whole batch. This module is that pin. Two of
the tests drive :meth:`IngestionPipelineService.ingest` (``dry_run=False``)
concurrently with a heartbeat coroutine and assert the loop kept making
progress; the third pins that the ``catalog_entry`` (``--catalog``) shape
resolves onto the same async job path rather than a separate synchronous
one.

These are the failure modes each test would catch if the fix regressed:

* :func:`test_nondryrun_large_spec_ingest_keeps_event_loop_responsive` —
  a register/commit pass that stopped yielding (one big synchronous
  batch) would freeze the loop *while the DB-commit runs* and so collapse
  the heartbeats that land inside that window. The proof is that in-window
  tick count, *not* the magnitude of any single gap: on a shared runner
  ambient scheduler jitter (~1.5 s observed, #2706) overlaps the ~1.7 s a
  non-yielding register batch would freeze for, so a wall-clock gap
  ceiling cannot tell load from a regression — but the in-window tick
  count can (a frozen register ticks near zero *during* its window
  regardless of runner speed). The register call is wrapped to stamp its
  window; the parse before it runs in ``asyncio.to_thread`` and would pad
  a whole-run count, which is why the window is measured on its own.
* :func:`test_blocking_parse_stays_off_the_event_loop` — dropping the
  ``asyncio.to_thread`` hop (running the parse on the loop) would freeze
  the loop for the whole parse; the deterministic injected block makes
  that crisp and CPU-speed-independent.
* :func:`test_spec_version_check_stays_off_the_event_loop` — running the
  spec-vs-label version check on the loop (dropping its
  ``asyncio.to_thread``) would freeze the loop for the whole download and
  parse that ``read_spec_info_version`` does, before the first ``await``
  of ``ingest()``.
* :func:`test_catalog_entry_ingest_rides_the_async_job_path` — a
  ``--catalog`` request that fell onto the synchronous branch would
  reintroduce the crash for the exact command the catalog next-step hint
  prints.

The pipeline is driven directly (not through the HTTP 202 wrapper): the
blocking risk lives inside ``ingest()``; the ``create_task`` wrapper only
detaches it. The grouping phase is stubbed to an empty result — it needs
an LLM and is out of scope for the responsiveness proof — while the real
parse + register passes run against the autouse-migrated sqlite engine.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations.ingest import GroupingResult, SpecSource
from meho_backplane.operations.ingest.api_schemas import IngestRequest
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService

_PRODUCT = "loadtest"
_VERSION = "1.0"
_IMPL_ID = "loadtest-rest"
_CONNECTOR_ID = f"{_IMPL_ID}-{_VERSION}"

#: The op count the canonical 7.5 MB vmware/9.0 signal carried. Kept at
#: the real number so this is a proof for the "1275-op class", not a
#: scaled-down proxy.
_OP_COUNT = 1275

#: Heartbeat cadence. The loop is polled every 10 ms; a gap materially
#: larger than this means the loop was starved for that long.
_HEARTBEAT_INTERVAL_S = 0.01

#: **The load-robust responsiveness signal.** Heartbeats that
#: must land *inside* the DB-commit window — the ``register_ingested_
#: operations`` call, stamped in the test by wrapping it. This is the leg
#: the crash signal implicated ("the DB-commit pass yields per-op rather
#: than blocking the loop for the whole batch"), so it is measured
#: directly rather than inferred from the whole run. Healthy: the 1275
#: per-op ``await session.flush()`` yields let the 10 ms heartbeat tick
#: ~72 times in the window (~269 under 8x CPU contention — a slower runner
#: *stretches* the window and ticks *more*, so the floor has headroom in
#: the safe direction). A register that stopped yielding (reverted to a
#: synchronous batch) freezes the window and ticks ~0 across it,
#: regardless of runner speed. 10 sits an order of magnitude below the
#: healthy count and infinitely above a regression — the same presence-
#: vs-absence shape #2706 gave the sibling parse-offload test.
#:
#: There is deliberately *no* ceiling on the magnitude of any single gap.
#: The earlier absolute 0.5 s single-gap ceiling false-failed on
#: loaded ``meho-runners-ci`` runners (1.203 s on #3384, 1.003 s on the
#: #3382 merge_group build, which ejected #3382 from the queue) while the
#: offload was working perfectly, because ambient scheduler jitter on a
#: saturated pool (~1.5 s observed in #2706) *overlaps* the ~1.7 s a
#: non-yielding register batch would freeze for — so no magnitude
#: threshold, absolute or ratio, can separate load from a regression on a
#: shared box. #2706 removed the same magnitude threshold from the sibling
#: parse-offload test for exactly this reason.
_MIN_TICKS_DURING_REGISTER = 10

#: Heartbeats that must land *inside* the injected 0.3 s parse block for
#: the offload to count as proven. At the 10 ms cadence an idle runner
#: delivers ~25-30; a regression (parse back on the loop) delivers 0,
#: because the loop cannot run at all while the block holds. 5 sits an
#: order of magnitude below the healthy count and infinitely above the
#: regression count, so it tolerates a heavily contended runner without
#: weakening what the test actually detects.
_MIN_TICKS_DURING_BLOCK = 5


def _synth_openapi_spec(op_count: int) -> str:
    """Build a structurally valid OpenAPI 3.1 spec with *op_count* GET ops.

    Synthesised programmatically rather than committed as a ~7 MB fixture:
    the DB-commit responsiveness proof needs *op count*, not real vendor
    bytes, and a checked-in multi-MB blob is a maintenance and repo-size
    cost the pin does not require. Each path carries a distinct
    ``operationId`` so the parser emits ``op_count`` non-colliding
    descriptor protos. ``info.version`` shares the major/minor band of the
    ``_VERSION`` label so the spec-vs-label cross-check proceeds.
    """
    paths: dict[str, Any] = {
        f"/resources/{i}": {
            "get": {
                "operationId": f"getResource{i}",
                "summary": f"Read resource {i}",
                "responses": {"200": {"description": "ok"}},
            }
        }
        for i in range(op_count)
    }
    return json.dumps(
        {
            "openapi": "3.1.0",
            "info": {"title": "Loadtest fixture", "version": "1.0.0"},
            "paths": paths,
        }
    )


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin the env vars engine / Operator construction depend on transitively."""
    from meho_backplane.settings import get_settings

    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    clear_registry()
    yield
    clear_registry()


def _operator() -> Operator:
    return Operator(
        sub=f"test-operator-{uuid.uuid4()}",
        name="Test Operator",
        email=None,
        raw_jwt="header.payload.signature",
        tenant_id=uuid.uuid4(),
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=True,
    )


def _stub_embedding() -> AsyncMock:
    """Stub the embedding service so the register pass never pulls fastembed."""
    service = AsyncMock()
    service.encode_one.return_value = [0.25] * 384
    service.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    service.dimension = 384
    return service


def _service(monkeypatch: pytest.MonkeyPatch) -> IngestionPipelineService:
    """A pipeline service wired to sqlite with the grouping phase stubbed out."""
    service = IngestionPipelineService(
        _operator(),
        sessionmaker=get_sessionmaker(),
        embedding_service=_stub_embedding(),
    )

    async def _no_grouping(**_kwargs: Any) -> GroupingResult:
        return GroupingResult(
            connector_id=_CONNECTOR_ID,
            groups_created=0,
            operations_assigned=0,
            operations_unassigned=0,
            llm_call_count=0,
            llm_duration_ms=0.0,
        )

    monkeypatch.setattr(service, "_run_grouping_phase", _no_grouping)
    return service


async def _run_with_heartbeat(work: Awaitable[Any]) -> tuple[Any, list[tuple[float, float]]]:
    """Await *work* while a heartbeat coroutine measures event-loop gaps.

    The heartbeat re-arms an ``asyncio.sleep(interval)`` in a loop and
    records the *actual* wall gap between wake-ups. Under a responsive
    loop each gap hugs ``interval``; a synchronous block on the loop
    stretches the gap spanning it to ~= the block duration, because the
    sleep's callback cannot fire until the loop is free again. The gap
    series is the loop-lag signal the assertions read.

    Returns ``(result, beats)`` where each beat is a
    ``(wake_time, gap)`` pair. The wake timestamp is what lets a caller
    attribute a gap to a *specific* window of the run — see
    :func:`test_blocking_parse_stays_off_the_event_loop`, which needs to
    distinguish "the loop was frozen while the parse ran" from "the
    runner was busy at some unrelated point".

    ``time.monotonic()`` rather than ``loop.time()``: the timestamps are
    compared against marks taken on a ``to_thread`` worker, where there
    is no running loop to ask. CPython's event loops use
    ``time.monotonic()`` for ``loop.time()`` anyway, so this is the same
    clock, just one that is legible from both sides.
    """
    stop = asyncio.Event()
    armed = asyncio.Event()
    beats: list[tuple[float, float]] = []

    async def _heartbeat() -> None:
        armed.set()
        prev = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(_HEARTBEAT_INTERVAL_S)
            now = time.monotonic()
            beats.append((now, now - prev))
            prev = now

    beat = asyncio.create_task(_heartbeat())
    # Arm the heartbeat *before* the work begins: let it run up to its
    # first parked ``asyncio.sleep``. Without this, a synchronous block at
    # the very start of *work* — before the heartbeat is ever scheduled —
    # would starve the heartbeat into recording *zero* ticks rather than
    # one long gap, so a stall at the head of the coroutine could slip past
    # a max-gap assertion. Armed, an on-loop block instead delays the
    # parked sleep's callback and surfaces as a single gap ~= its duration.
    await armed.wait()
    await asyncio.sleep(_HEARTBEAT_INTERVAL_S)
    try:
        result = await work
    finally:
        stop.set()
        await beat
    return result, beats


@pytest.mark.asyncio
async def test_nondryrun_large_spec_ingest_keeps_event_loop_responsive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-dry-run 1275-op ingest commits every op without starving the loop.

    Drives the real parse + register (DB-commit) passes against sqlite —
    the one leg the crash signal implicated that was not yet pinned
    end-to-end — while a heartbeat measures loop lag. Asserts the commit
    landed all 1275 ops (so this is genuinely the non-dry-run path, not a
    parse-only dry run) and, as the load-robust responsiveness guarantee,
    that the loop kept ticking *inside the DB-commit window* — the
    register call is wrapped to stamp its start/end so the heartbeats that
    landed during it can be counted directly. That in-window tick count,
    not the magnitude of any single gap, is the proof (see
    ``_MIN_TICKS_DURING_REGISTER`` for why a wall-clock ceiling cannot
    survive a shared runner).
    """
    from meho_backplane.operations.ingest import pipeline as _pipeline_mod

    service = _service(monkeypatch)
    spec = SpecSource(uri="spec:loadtest-large", content=_synth_openapi_spec(_OP_COUNT))

    # Wrap the DB-commit call to stamp the window it runs in. The register
    # is where the per-op yielding the crash fix introduced must hold; the
    # parse before it runs in ``asyncio.to_thread`` and would pad a
    # whole-run count even if the register froze, so the register window is
    # measured on its own. Same shape as the sibling parse-offload test,
    # which stamps its injected block window.
    real_register = _pipeline_mod.register_ingested_specs
    register_window: list[float] = []

    async def _timed_register(*args: Any, **kwargs: Any) -> Any:
        register_window.append(time.monotonic())
        result = await real_register(*args, **kwargs)
        register_window.append(time.monotonic())
        return result

    monkeypatch.setattr(_pipeline_mod, "register_ingested_specs", _timed_register)

    result, beats = await _run_with_heartbeat(
        service.ingest(
            product=_PRODUCT,
            version=_VERSION,
            impl_id=_IMPL_ID,
            specs=[spec],
            tenant_id=None,
            dry_run=False,
        )
    )

    # The full non-dry-run commit landed — every op persisted.
    assert result.ingestion.inserted_count == _OP_COUNT, result.ingestion
    assert result.ingestion.connector_registered is True

    # The register ran exactly once (single spec) so the window is
    # unambiguous.
    assert len(register_window) == 2, "the DB-commit pass did not run exactly once"
    register_start, register_end = register_window

    # The guarantee: the loop kept ticking *while the DB-commit pass ran*.
    # A register that stopped yielding (one synchronous batch) freezes the
    # window and this count collapses to ~0, regardless of runner speed; a
    # yielding register ticks ~72 in the window healthy, more under load.
    # Magnitude of any single gap is deliberately NOT asserted: on a shared
    # runner ambient jitter (~1.5 s, #2706) overlaps a register-freeze
    # regression (~1.7 s), so only the in-window tick count separates load
    # from a real regression. See _MIN_TICKS_DURING_REGISTER for the full
    # rationale.
    ticks_in_register = [gap for wake, gap in beats if register_start <= wake <= register_end]
    assert len(ticks_in_register) >= _MIN_TICKS_DURING_REGISTER, (
        f"only {len(ticks_in_register)} heartbeats landed inside the "
        f"{register_end - register_start:.3f}s DB-commit window "
        f"(need >= {_MIN_TICKS_DURING_REGISTER}); the register/commit pass "
        "stopped yielding — it is blocking the loop for the whole batch "
        "rather than awaiting per-op"
    )


@pytest.mark.asyncio
async def test_blocking_parse_stays_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deliberately-blocking parse must not freeze the loop — proving the ``to_thread`` hop.

    Deterministic companion to the timing-sensitive end-to-end test:
    instead of relying on the real parse being CPU-heavy enough to expose
    an on-loop regression, inject a fixed blocking ``time.sleep`` into the
    parse call. Because ``_parse_spec`` runs it via
    ``asyncio.to_thread``, the block executes on a worker thread and the
    loop stays free — the heartbeat keeps ticking and the worst gap stays
    far below the block. If the ``to_thread`` hop were removed the block
    would run on the loop and the worst gap would be >= the block, failing
    this test regardless of the runner's CPU speed.
    """
    block_s = 0.3
    real_parse = None
    from meho_backplane.operations.ingest import pipeline as _pipeline_mod

    real_parse = _pipeline_mod.parse_openapi_with_provenance

    # Marks bounding the injected block, stamped from whichever context the
    # parse actually runs in. They convert the assertions below from "was
    # any gap large?" (which a busy runner can trip on its own) into "was
    # the loop alive *while the block held*?" — the property under test.
    block_window: list[float] = []

    def _blocking_parse(*args: Any, **kwargs: Any) -> Any:
        # Runs on the ``to_thread`` worker in the real code path; the
        # blocking sleep here therefore must not be visible to the loop.
        block_window.append(time.monotonic())
        time.sleep(block_s)
        block_window.append(time.monotonic())
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(_pipeline_mod, "parse_openapi_with_provenance", _blocking_parse)

    service = _service(monkeypatch)
    # A tiny spec keeps the register pass negligible so the block dominates
    # the run and the assertion isolates the parse-offload property.
    spec = SpecSource(uri="spec:loadtest-tiny", content=_synth_openapi_spec(3))

    _result, beats = await _run_with_heartbeat(
        service.ingest(
            product=_PRODUCT,
            version=_VERSION,
            impl_id=_IMPL_ID,
            specs=[spec],
            tenant_id=None,
            dry_run=False,
        )
    )

    assert len(block_window) == 2, "the patched parse did not run exactly once"
    block_start, block_end = block_window

    # Heartbeats that woke *inside* the block. If the ``to_thread`` hop were
    # removed the loop would be frozen for the whole block and this would be
    # empty; offloaded, the 10 ms cadence yields ~25-30.
    #
    # This is deliberately a presence-vs-absence signal rather than a
    # gap-magnitude threshold. The previous assertion (`max(gaps) <
    # block_s / 2`) inferred the property from how large the worst gap in
    # the *entire run* was, which conflates two unrelated things: the loop
    # being blocked by the parse, and the runner simply being busy. On a
    # saturated CI runner ambient scheduling jitter alone reached 0.174 s
    # and 1.522 s against that 0.15 s threshold, failing the test while the
    # offload was working perfectly. Tick count degrades gracefully instead
    # — a runner 5x slower still delivers ~5 ticks, against 0 for a real
    # regression.
    ticks_in_block = [gap for wake, gap in beats if block_start <= wake <= block_end]
    assert len(ticks_in_block) >= _MIN_TICKS_DURING_BLOCK, (
        f"only {len(ticks_in_block)} heartbeats landed inside the {block_s}s parse "
        f"(need >= {_MIN_TICKS_DURING_BLOCK}); the loop was not free while the parse "
        "ran, so the parse is not being offloaded (asyncio.to_thread regressed)"
    )

    # Belt-and-braces: no single gap *overlapping* the block spanned it. An
    # on-loop block produces exactly one such gap, >= block_s. Restricting
    # to overlapping gaps keeps an unrelated stall elsewhere in the run
    # (register pass, sqlite commit, a noisy neighbour) from failing this.
    spanning = [gap for wake, gap in beats if wake > block_start and (wake - gap) < block_end]
    worst_spanning = max(spanning, default=0.0)
    assert worst_spanning < block_s, (
        f"a {worst_spanning:.3f}s gap spanned the {block_s}s parse window; "
        "the loop was frozen for the block's duration (asyncio.to_thread regressed)"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True], ids=["real-run", "dry-run"])
async def test_spec_version_check_stays_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    """A slow, blocking ``read_spec_info_version`` must not freeze the loop.

    ``ingest()`` checks each spec's ``info.version`` against the label
    before it parses anything. The helper downloads and parses the whole
    spec with blocking calls, so ``ingest()`` runs the check in
    ``asyncio.to_thread``. Here the helper is replaced with a stub that
    blocks for a fixed time. Offloaded, the heartbeat keeps ticking while
    the stub blocks. On the loop, no heartbeat can land inside the block.

    Same tick-count shape as :func:`test_blocking_parse_stays_off_the_event_loop`:
    the test counts heartbeats inside the block and checks no time limit,
    so a busy runner cannot fail it. Both the real run (used by the
    background and the blocking request) and the dry run go through the
    same call in ``ingest()``.
    """
    from meho_backplane.operations.ingest import pipeline as _pipeline_mod

    block_s = 0.3
    block_window: list[float] = []

    def _blocking_read_version(uri: str, *, content: str | None = None) -> str | None:
        block_window.append(time.monotonic())
        time.sleep(block_s)
        block_window.append(time.monotonic())
        return "1.0.0"

    monkeypatch.setattr(_pipeline_mod, "read_spec_info_version", _blocking_read_version)

    service = _service(monkeypatch)
    spec = SpecSource(uri="spec:loadtest-tiny", content=_synth_openapi_spec(3))

    _result, beats = await _run_with_heartbeat(
        service.ingest(
            product=_PRODUCT,
            version=_VERSION,
            impl_id=_IMPL_ID,
            specs=[spec],
            tenant_id=None,
            dry_run=dry_run,
        )
    )

    assert len(block_window) == 2, "the patched version check did not run exactly once"
    block_start, block_end = block_window

    ticks_in_block = [gap for wake, gap in beats if block_start <= wake <= block_end]
    assert len(ticks_in_block) >= _MIN_TICKS_DURING_BLOCK, (
        f"only {len(ticks_in_block)} heartbeats landed inside the {block_s}s version "
        f"check (need >= {_MIN_TICKS_DURING_BLOCK}); the loop was not free while "
        "read_spec_info_version ran, so the check is not offloaded "
        "(asyncio.to_thread regressed)"
    )


def _install_fake_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the ingest route's ``load_catalog`` at a single synthetic entry.

    ``load_catalog`` is ``lru_cache``-d and imported into the route module,
    so the cache is cleared and the route-module symbol is patched — the
    same swap the existing route tests use.
    """
    from meho_backplane.operations.ingest import catalog as _catalog_mod
    from meho_backplane.operations.ingest.catalog import (
        ConnectorSpecCatalog,
        ConnectorSpecEntry,
    )

    fake = ConnectorSpecCatalog(
        entries=(
            ConnectorSpecEntry(
                product=_PRODUCT,
                version=_VERSION,
                impl_id=_IMPL_ID,
                requires_connector_class="GenericRestConnector",
                upstream=("https://catalog.test/loadtest/spec.yaml",),
            ),
        )
    )
    _catalog_mod.load_catalog.cache_clear()
    import meho_backplane.api.v1.connectors_ingest as _route_mod

    monkeypatch.setattr(_route_mod, "load_catalog", lambda: fake)


def test_catalog_entry_ingest_rides_the_async_job_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``catalog_entry`` (``--catalog``) request resolves onto the async 202 path.

    The catalog next-step hint prints
    ``meho connector ingest --catalog <product>/<version>`` as the
    remediation for an un-ingested connector. That command is only safe if
    it rides the off-thread job path rather than the synchronous pass that
    crashed the pod. The route resolves ``catalog_entry`` to the
    explicit-quadruple shape *before* the sync-vs-async branch, so a
    resolved catalog body carries the request's ``async_`` / ``dry_run``
    verbatim and takes the identical branch. This pins that invariant: the
    resolved body defaults to ``async_=True`` / ``dry_run=False``, which is
    exactly the ``202`` + job-handle path.
    """
    _install_fake_catalog(monkeypatch)
    from meho_backplane.api.v1.connectors_ingest import _resolve_catalog_entry_if_set

    body = IngestRequest(catalog_entry=f"{_PRODUCT}/{_VERSION}")
    resolved, _compat = _resolve_catalog_entry_if_set(body)

    # Resolved into the explicit-quadruple shape the shared pipeline path
    # consumes — the catalog shape is sugar over the same dispatch.
    assert resolved.catalog_entry is None
    assert resolved.product == _PRODUCT
    assert resolved.version == _VERSION
    assert resolved.impl_id == _IMPL_ID
    assert [s.uri for s in resolved.specs] == ["https://catalog.test/loadtest/spec.yaml"]

    # The route dispatches synchronously iff ``dry_run or not async_``.
    # A default catalog request is neither, so it takes the async job path.
    assert resolved.dry_run is False
    assert resolved.async_ is True
    takes_sync_path = resolved.dry_run or not resolved.async_
    assert takes_sync_path is False, (
        "a --catalog ingest fell onto the synchronous pass — it must ride "
        "the same 202 + job-handle path the async default provides"
    )
