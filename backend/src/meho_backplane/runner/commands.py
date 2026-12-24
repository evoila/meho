# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Take signed gateway commands from MEHO, run each once, and report each result.

A command is one operation that MEHO approved and signed for this runner:
an approved low-risk change, or a one-off read. The runner asks for commands
in the time between two ticks (:func:`meho_backplane.runner.loop._run_loop`),
in the same task as the ticks. So a runner that hangs also stops asking, and
MEHO sees that it is not alive.

The runner takes commands only when ``SATELLITE_WRITE_VERIFY_KEY`` is set.
Without that key it cannot check a signature, so it could only refuse them.

Order of one command:

1. The id is written to disk, then the command is checked and run
   (:func:`~meho_backplane.runner.executor.execute_command_once`). The same
   id never runs again, also after a restart.
2. The result is written to disk, then sent with the effect records of the
   change.
3. The next command is taken only when MEHO has the result and every effect
   record: a new change must not run while the record of the last one is
   missing. Records that do not fit in the report go out right after it. The
   runner sends a waiting result again after each tick, always with the same
   records. When MEHO answers that the effect records do not continue its
   chain, the runner takes no more commands until it is restarted. While it
   cannot read its own files, it sends no result and takes no command.

A runner that stopped in the middle of a command reports it as failed with
:data:`INTERRUPTED`, because it cannot know whether the change was made.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import structlog
from pydantic import ValidationError

from meho_backplane.runner.client import EFFECT_CHAIN_TAMPER, RunnerClient, RunnerClientError
from meho_backplane.runner.effect_audit import (
    EFFECT_RECORDS_PER_REPORT_MAX,
    EffectAuditChain,
    EffectAuditRecord,
    EffectChainStateError,
)
from meho_backplane.runner.executor import execute_command_once
from meho_backplane.runner.settings import RunnerSettings, write_verify_key
from meho_backplane.runner.spool import CommandStoreStateError, ExecutedCommandStore
from meho_backplane.runner.wire import (
    COMMAND_ANSWER_MAX_BYTES,
    GatewayCommandEnvelope,
    GatewayResultBody,
    ResolvedTargetDescriptor,
    RunnerResult,
    RunnerWorkItem,
)

__all__ = [
    "ALREADY_REPORTED",
    "INTERRUPTED",
    "CommandWorker",
    "open_command_worker",
    "work_item_of",
]

#: The longest time one request for a command waits at MEHO, in seconds.
_POLL_WAIT_SECONDS: Final[int] = 25

#: Pause after an empty answer, so a proxy that ends the wait early does not
#: make the runner ask without a break.
_EMPTY_POLL_PAUSE_SECONDS: Final[float] = 1.0

#: The error of a command that was recorded but has no stored result.
INTERRUPTED: Final[str] = (
    "interrupted: the runner stopped while it ran this command and does not know "
    "whether it took effect; check the system before you ask again"
)

#: The error of a command MEHO delivers again after this runner reported it.
ALREADY_REPORTED: Final[str] = (
    "duplicate_delivery: this runner took this command before and reported its "
    "result then; it did not run it again"
)

_INCOMPLETE: Final[str] = "command_incomplete: the command lacks data the runner needs to run it"


def _log() -> structlog.typing.FilteringBoundLogger:
    # Fetched on each call, like meho_backplane.runner.loop._log.
    logger: structlog.typing.FilteringBoundLogger = structlog.get_logger(__name__)
    return logger


def work_item_of(envelope: GatewayCommandEnvelope) -> RunnerWorkItem | None:
    """Build the work item of a delivered command, or ``None`` when data is missing.

    Nothing here is trusted: the signature check runs on the built item.
    """
    dispatch = envelope.dispatch
    if dispatch is None or envelope.safety_level is None:
        return None
    expires_at = envelope.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        # The signature reads a time without a zone as UTC; so does this.
        expires_at = expires_at.replace(tzinfo=UTC)
    try:
        target = (
            ResolvedTargetDescriptor.model_validate(envelope.target_descriptor)
            if envelope.target_descriptor is not None
            else None
        )
    except ValidationError:
        return None
    return RunnerWorkItem(
        check_ref=f"command:{envelope.id}",
        op_id=envelope.op_id,
        product=dispatch.product,
        version=dispatch.version,
        impl_id=dispatch.impl_id,
        handler_ref=dispatch.handler_ref,
        params=envelope.params,
        safety_level=envelope.safety_level,
        principal=dispatch.principal,
        target_descriptor=target,
        signature=envelope.signature,
        expires_at=expires_at,
        package_set=dispatch.package_set,
    )


def _refused(command_id: str, op_id: str, error: str) -> RunnerResult:
    """The result of a command that was not run."""
    return RunnerResult(
        result_uid=uuid.uuid4().hex,
        check_ref=f"command:{command_id}",
        op_id=op_id,
        status="refused",
        error=error,
        produced_at=datetime.now(UTC),
    )


def _report_of(
    command_id: str, result: RunnerResult | None, records: list[EffectAuditRecord]
) -> GatewayResultBody:
    """The report of one command: its outcome, its answer and *records*."""
    succeeded = result is not None and result.status == "ok"
    answer = result.result if result is not None and isinstance(result.result, dict) else None
    error = result.error if result is not None else INTERRUPTED
    size = len(json.dumps(answer, separators=(",", ":")).encode("utf-8"))
    if size > COMMAND_ANSWER_MAX_BYTES:
        answer = None
        error = f"answer too large: {size} bytes, the limit is {COMMAND_ANSWER_MAX_BYTES}"
    return GatewayResultBody(
        command_id=uuid.UUID(command_id),
        outcome="succeeded" if succeeded else "failed",
        result=answer,
        error=error,
        effect_records=records,
    )


class CommandWorker:
    """Takes the commands of one runner, one at a time."""

    def __init__(
        self,
        *,
        client: RunnerClient,
        store: ExecutedCommandStore,
        chain: EffectAuditChain,
        runner_id: str,
    ) -> None:
        self._client = client
        self._store = store
        self._chain = chain
        self._runner_id = runner_id
        self._stopped = False

    async def serve_until(self, deadline: float) -> None:
        """Take and run commands until *deadline* (event loop time).

        Returns early when MEHO cannot be reached or does not take a result;
        the caller waits for the deadline and tries again after the next tick.
        """
        loop = asyncio.get_running_loop()
        while await self.report_waiting():
            wait = min(_POLL_WAIT_SECONDS, int(deadline - loop.time()))
            if wait < 1:
                return
            try:
                envelope = await self._client.fetch_next_command(wait)
            except RunnerClientError as exc:
                _log().warning("runner_command_fetch_failed", error=str(exc))
                return
            if envelope is None:
                await asyncio.sleep(_EMPTY_POLL_PAUSE_SECONDS)
                continue
            await self._run(envelope)

    async def _run(self, envelope: GatewayCommandEnvelope) -> None:
        """Run one delivered command at most once. The result waits on disk for the report."""
        command_id = str(envelope.id)
        if self._store.is_reported(command_id):
            # MEHO lost the first report, for example in a restored database.
            _log().warning("runner_command_delivered_again", command_id=command_id)
            self._store.report_again(
                command_id, _refused(command_id, envelope.op_id, ALREADY_REPORTED)
            )
            return
        item = work_item_of(envelope)
        if item is None:
            _log().error("runner_command_incomplete", command_id=command_id, op_id=envelope.op_id)
            if self._store.record(command_id):
                self._store.store_result(
                    command_id, _refused(command_id, envelope.op_id, _INCOMPLETE)
                )
            return
        result = await execute_command_once(
            command_id,
            item,
            self._store,
            runner_id=self._runner_id,
            effect_chain=self._chain,
        )
        _log().info(
            "runner_command_done",
            command_id=command_id,
            op_id=envelope.op_id,
            status=result.status,
        )

    async def report_waiting(self) -> bool:
        """Send every result and effect record MEHO does not have yet.

        True when the next command may be taken: MEHO has everything. After any
        failure, also when MEHO does not know the command, the result and its
        records stay and are sent again later. They also stay while the runner
        cannot read its files: a report without them would look complete.
        """
        if self._stopped:
            return False
        command_id: str | None = None
        try:
            for command_id in self._store.unreported():
                await self._report(command_id)
            command_id = None
            await self._send_other_records()
        except EffectChainStateError as exc:
            _log().error("runner_effect_chain_unreadable", error=str(exc))
            return False
        except CommandStoreStateError as exc:
            _log().error("runner_command_store_unreadable", command_id=command_id, error=str(exc))
            return False
        except RunnerClientError as exc:
            self._stopped = exc.code == EFFECT_CHAIN_TAMPER
            log = _log().error if self._stopped else _log().warning
            log(
                "runner_command_report_failed",
                command_id=command_id,
                error=str(exc),
                takes_commands=not self._stopped,
            )
            return False
        return True

    async def _report(self, command_id: str) -> None:
        """Send the result of one command with the oldest waiting effect records.

        The last record of the report is fixed on disk before the first try.
        MEHO takes a result and its records together, once. So when it answers
        that it already has the result, it has exactly these records.
        """
        records = self._chain.unforwarded()
        oldest = records[:EFFECT_RECORDS_PER_REPORT_MAX]
        last = self._store.last_record_of_report(command_id, oldest[-1].seq if oldest else -1)
        batch = [record for record in records if record.seq <= last]
        await self._client.post_command_result(
            _report_of(command_id, self._store.load_result(command_id), batch)
        )
        # The records first: a crash between the two sends the report again,
        # and MEHO answers that it already has it.
        self._chain.mark_forwarded(last)
        self._store.mark_reported(command_id)

    async def _send_other_records(self) -> None:
        """Send the effect records that no result report carried, in parts."""
        while batch := self._chain.unforwarded()[:EFFECT_RECORDS_PER_REPORT_MAX]:
            await self._client.post_effect_records(batch)
            self._chain.mark_forwarded(batch[-1].seq)


def open_command_worker(settings: RunnerSettings, client: RunnerClient) -> CommandWorker | None:
    """The command worker of this runner, or ``None`` when it has no key to check signatures."""
    if not write_verify_key():
        _log().info("runner_commands_off", reason="SATELLITE_WRITE_VERIFY_KEY is not set")
        return None
    folder = Path(settings.spool_dir)
    return CommandWorker(
        client=client,
        store=ExecutedCommandStore(folder / "commands"),
        chain=EffectAuditChain(folder / "effect-chain", runner_id=settings.runner_id),
        runner_id=settings.runner_id,
    )
