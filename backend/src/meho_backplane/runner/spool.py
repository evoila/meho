# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""On-disk retry spool for result batches that failed to POST.

When the uplink to central is down, a satellite runner keeps executing
locally and persists each un-posted :class:`RunnerResultBatch` to a plain
JSON file. The next tick drains the spool oldest-first, stopping at the
first re-post failure so ordering is preserved and a still-down uplink
does not spin.

Design:

* **One file per batch**, named ``<epoch_ms>-<seq>-<uuid4>.json`` so a
  lexical sort is chronological. ``<seq>`` is a per-instance monotonic
  counter that disambiguates batches written within the same millisecond
  (deterministic drain / drop order); ``<epoch_ms>`` keeps files written
  across process restarts ordered.
* **Atomic writes** — content is written to a ``.tmp`` sibling then
  :func:`os.replace`\\d into place, so a crash mid-write never leaves a
  half-written batch a later drain would choke on.
* **Set-aside folder** — a batch that MEHO refuses every time is moved to the
  ``set-aside`` folder inside the spool folder, together with the status and
  the code MEHO answered with (no free text), and a mark that says whether
  MEHO has saved the notice of that batch. The runner reads the folder only
  to send the notices that MEHO has not saved, and the count; it never sends
  a set-aside batch again. It keeps at most ``max_files`` batches: before one more
  is set aside past the limit, the oldest set-aside batch is removed and a
  warning names its file, its status and its code.
* **Bounded** — before each write, oldest files are dropped until adding
  one more stays within ``max_files``; each drop logs a warning. A runner
  partitioned for a long time sheds the oldest results rather than filling
  the disk.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import structlog
from pydantic import Field

from meho_backplane.runner.result_clean import clean_result
from meho_backplane.runner.wire import (
    RESULTS_PER_BATCH_MAX,
    RunnerResult,
    RunnerResultBatch,
    SetAsideNotice,
)

__all__ = ["CommandStoreStateError", "ExecutedCommandStore", "ResultSpool"]


def _log() -> structlog.typing.FilteringBoundLogger:
    """Get the logger on each call, not once at import.

    A module-level logger keeps an old log setup, and ``capture_logs`` in a
    later test then misses its lines. See ``_log`` in
    :mod:`meho_backplane.runner.loop` for the full reason.
    """
    return cast("structlog.typing.FilteringBoundLogger", structlog.get_logger(__name__))


_TMP_SUFFIX = ".tmp"

#: File ending that marks a gateway command whose result MEHO has.
_REPORTED_SUFFIX = ".reported"

#: File ending that holds the number of the last effect record in the report
#: of a gateway command.
_RECORDS_SUFFIX = ".records"

#: How long the marker of a reported command is kept: one day. A command
#: expires minutes after it is made, and the runner refuses an expired one, so
#: an older marker is not needed to stop a second run.
_REPORTED_KEEP_SECONDS = 24 * 60 * 60
_SET_ASIDE_DIR = "set-aside"
#: The mark in a set-aside file: true once MEHO saved its notice, or once the
#: runner dropped it.
_NOTICE_DONE = "notice_done"


class _StoredBatch(RunnerResultBatch):
    """A batch read back from disk, with no length limit.

    A runner older than :data:`RESULTS_PER_BATCH_MAX` could write a longer one.
    """

    results: list[RunnerResult] = Field(default_factory=list)


def _cleaned(results: list[RunnerResult]) -> list[RunnerResult]:
    """*results* with secret values taken out, before they are written again.

    A runner older than the cleanup stored them as they came. Cleaning a
    result that is already clean does not change it.
    """
    return [clean_result(item, connector_id=None, tenant=None) for item in results]


def _tmp_of(path: Path) -> Path:
    """The file that holds the content of *path* until it is complete."""
    return path.with_name(path.name + _TMP_SUFFIX)


def _batch_files(folder: Path) -> list[Path]:
    """Return the batch files of *folder*, oldest-first. Excludes ``.tmp``."""
    return sorted(p for p in folder.glob("*.json") if not p.name.endswith(_TMP_SUFFIX))


class ResultSpool:
    """A directory of un-posted result batches, drained oldest-first."""

    def __init__(self, spool_dir: str | os.PathLike[str], *, max_files: int) -> None:
        self._dir = Path(spool_dir)
        self._max_files = max_files
        self._seq = itertools.count()
        #: True when the last :meth:`load_oldest_first` had to stop before a
        #: file it could not split: saved results still wait.
        self.held_back = False

    def _list_files(self) -> list[Path]:
        """Return spooled batch files, oldest-first. Excludes ``.tmp``."""
        if not self._dir.exists():
            return []
        return _batch_files(self._dir)

    def write_batch(self, batch: RunnerResultBatch) -> Path:
        """Persist *batch* atomically and return its file path."""
        self._dir.mkdir(parents=True, exist_ok=True)
        self._enforce_cap()
        name = f"{int(time.time() * 1000):013d}-{next(self._seq):06d}-{uuid.uuid4().hex}.json"
        final = self._dir / name
        tmp = self._dir / (name + _TMP_SUFFIX)
        tmp.write_text(batch.model_dump_json(), encoding="utf-8")
        os.replace(tmp, final)
        _log().info("runner_spool_write", path=str(final), results=len(batch.results))
        return final

    def load_oldest_first(self) -> list[tuple[Path, RunnerResultBatch]]:
        """Return ``(path, batch)`` pairs, oldest-first.

        Unreadable / corrupt files are logged and skipped rather than
        stalling the drain — a truncated file from a crashed write should
        not wedge the spool forever. The log line names only the error class:
        the message of a check error can quote the file, and the file can hold
        a secret value that a runner older than the cleanup wrote.

        A file with more than :data:`RESULTS_PER_BATCH_MAX` results (written
        by a runner older than that limit) is split into files MEHO takes, in
        the same place in the order. When the split fails (a full disk), the
        list ends before that file and :attr:`held_back` is true, so no newer
        result goes out ahead of it. The next tick tries again.
        """
        self.held_back = False
        out: list[tuple[Path, RunnerResultBatch]] = []
        for path in self._list_files():
            try:
                stored = _StoredBatch.model_validate_json(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                _log().warning("runner_spool_unreadable", path=str(path), error=type(exc).__name__)
                continue
            if len(stored.results) <= RESULTS_PER_BATCH_MAX:
                batch = RunnerResultBatch(runner_id=stored.runner_id, results=stored.results)
                out.append((path, batch))
                continue
            try:
                out.extend(self._split(path, stored))
            except OSError as exc:
                _log().warning(
                    "runner_spool_split_failed", path=str(path), error=type(exc).__name__
                )
                self.held_back = True
                break
        return out

    def _split(self, path: Path, stored: _StoredBatch) -> list[tuple[Path, RunnerResultBatch]]:
        """Replace the long file at *path* by files of at most the limit; all of them or none.

        The parts are named ``<old name>-<part>.json``, so they sort where the
        old file was and in their own order. Every part is written to its
        ``.tmp`` file before the first one is put in place, and the old file is
        removed last. An ``OSError`` on the way removes the parts again and
        leaves the old file. A crash on the way can send some results twice;
        MEHO saves a result once (by ``result_uid``). The results are cleaned
        of secret values first: an older runner stored them as they came.
        """
        results = _cleaned(stored.results)
        parts = [
            (
                path.with_name(f"{path.stem}-{part:04d}.json"),
                RunnerResultBatch(
                    runner_id=stored.runner_id,
                    results=results[start : start + RESULTS_PER_BATCH_MAX],
                ),
            )
            for part, start in enumerate(range(0, len(results), RESULTS_PER_BATCH_MAX))
        ]
        try:
            for final, batch in parts:
                _tmp_of(final).write_text(batch.model_dump_json(), encoding="utf-8")
            for final, _batch in parts:
                os.replace(_tmp_of(final), final)
        except OSError:
            for final, _batch in parts:
                for leftover in (_tmp_of(final), final):
                    with contextlib.suppress(OSError):
                        leftover.unlink(missing_ok=True)
            raise
        self.remove(path)
        _log().info("runner_spool_split", path=str(path), results=len(results), parts=len(parts))
        return parts

    def remove(self, path: Path) -> None:
        """Delete a spooled file after it has been re-posted."""
        with contextlib.suppress(FileNotFoundError):
            path.unlink()

    def set_aside(
        self, path: Path, batch: RunnerResultBatch, *, status: int, code: str | None
    ) -> None:
        """Move the spooled batch at *path* to the set-aside folder, with its reason.

        The new file holds the status, the code, the time and the batch. The
        spool file is removed after the new file is in place. The results are
        cleaned of secret values, also those an older runner stored.
        """
        target_dir = self._dir / _SET_ASIDE_DIR
        target_dir.mkdir(parents=True, exist_ok=True)
        self._enforce_set_aside_cap(target_dir)
        final = target_dir / path.name
        tmp = target_dir / (path.name + _TMP_SUFFIX)
        record = {
            "status": status,
            "code": code,
            "set_aside_at": datetime.now(UTC).isoformat(),
            _NOTICE_DONE: False,
            "batch": json.loads(
                batch.model_copy(update={"results": _cleaned(batch.results)}).model_dump_json()
            ),
        }
        tmp.write_text(json.dumps(record), encoding="utf-8")
        os.replace(tmp, final)
        self.remove(path)
        _log().warning(
            "runner_batch_set_aside",
            path=str(final),
            results=len(batch.results),
            status=status,
            code=code,
        )

    @staticmethod
    def notices_of(
        batch: RunnerResultBatch, *, status: int, code: str | None
    ) -> list[SetAsideNotice]:
        """The notices for the results of a set-aside *batch*."""
        return [
            SetAsideNotice(
                check_ref=result.check_ref,
                result_uid=result.result_uid,
                status=status,
                code=code,
                produced_at=result.produced_at,
            )
            for result in batch.results
        ]

    def waiting_notices(self) -> list[tuple[str, list[SetAsideNotice]]]:
        """The notices of each set-aside file whose notice MEHO has not saved, oldest-first.

        A file that cannot be read is left out; the count still names it.
        """
        target_dir = self._dir / _SET_ASIDE_DIR
        if not target_dir.exists():
            return []
        out: list[tuple[str, list[SetAsideNotice]]] = []
        for path in _batch_files(target_dir):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                if record.get(_NOTICE_DONE) is True:
                    continue
                batch = _StoredBatch.model_validate(record["batch"])
                notices = self.notices_of(batch, status=record["status"], code=record.get("code"))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            out.append((path.name, notices))
        return out

    def mark_notices_done(self, names: list[str]) -> None:
        """Mark the set-aside files *names*: their notices are not sent again.

        A mark that cannot be written (a full disk, a folder that cannot be
        written) is logged once for its file, and the runner goes on with its
        tick. The notice of that file may then go out again on a later tick;
        MEHO saves a notice it already has only once. The results of the file
        are cleaned of secret values before it is written again.
        """
        target_dir = self._dir / _SET_ASIDE_DIR
        for name in names:
            path = target_dir / name
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                batch = _StoredBatch.model_validate(record["batch"])
                batch = batch.model_copy(update={"results": _cleaned(batch.results)})
                record["batch"] = json.loads(batch.model_dump_json())
                record[_NOTICE_DONE] = True
            except (OSError, ValueError, KeyError, TypeError):
                # Removed by the folder limit, or unreadable: nothing to mark.
                continue
            tmp = target_dir / (name + _TMP_SUFFIX)
            try:
                tmp.write_text(json.dumps(record), encoding="utf-8")
                os.replace(tmp, path)
            except OSError as exc:
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)
                _log().warning("runner_set_aside_mark_failed", path=name, error=str(exc))

    def _enforce_set_aside_cap(self, target_dir: Path) -> None:
        """Remove the oldest set-aside batches until one more stays within ``max_files``."""
        files = _batch_files(target_dir)
        while files and len(files) >= self._max_files:
            oldest = files.pop(0)
            status: object = None
            code: object = None
            with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):
                record = json.loads(oldest.read_text(encoding="utf-8"))
                status, code = record.get("status"), record.get("code")
            with contextlib.suppress(FileNotFoundError):
                oldest.unlink()
            _log().warning(
                "runner_set_aside_overflow_drop",
                path=oldest.name,
                status=status,
                code=code,
                max_files=self._max_files,
            )

    def set_aside_summary(self) -> tuple[int, datetime | None]:
        """Return how many batches are set aside and when the newest was set aside."""
        target_dir = self._dir / _SET_ASIDE_DIR
        if not target_dir.exists():
            return 0, None
        files = _batch_files(target_dir)
        newest: datetime | None = None
        for path in files:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))["set_aside_at"]
                at = datetime.fromisoformat(raw)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            newest = at if newest is None or at > newest else newest
        return len(files), newest

    def _enforce_cap(self) -> None:
        """Drop oldest files until one more write stays within the cap."""
        files = self._list_files()
        while len(files) >= self._max_files:
            oldest = files.pop(0)
            with contextlib.suppress(FileNotFoundError):
                oldest.unlink()
            _log().warning(
                "runner_spool_overflow_drop",
                path=str(oldest),
                max_files=self._max_files,
            )


class CommandStoreStateError(Exception):
    """The files of the gateway commands cannot be read, so nobody knows what waits."""


class ExecutedCommandStore:
    """Persisted record-before-execute set of gateway command ids (#2500).

    The runner's half of the at-most-once guarantee: a gateway command's
    UUID is the request id, and it is recorded on disk **before** the
    handler is dispatched, so a crash between record and execute still
    refuses re-execution on redelivery. The produced :class:`RunnerResult`
    is persisted alongside the marker so a redelivery whose central
    consumption latch has not yet closed can be **re-submitted** rather than
    re-run (the centre's ``consumed_at`` latch makes re-submission safe).

    One file per command id, ``<command_id>.json``, in a dedicated subdir of
    the runner's spool directory:

    * :meth:`record` atomically creates an empty marker (``O_CREAT|O_EXCL``),
      returning ``True`` only for the caller that created it — the
      record-before-execute step.
    * :meth:`store_result` atomically overwrites the marker with the result
      JSON (tmp + :func:`os.replace`), after the handler ran.
    * :meth:`load_result` returns the stored result, or ``None`` when the
      marker is still empty (recorded but the execution never produced a
      stored result — e.g. a crash mid-dispatch). A result it cannot read is
      an error, never ``None``.
    * :meth:`mark_reported` puts a ``<command_id>.reported`` file next to it
      once MEHO has the result, and empties the result. :meth:`unreported`
      lists the ids without one, so a restarted runner still reports them.
    * :meth:`last_record_of_report` keeps the number of the last effect record
      a report carries in ``<command_id>.records``, from before the first try
      until MEHO has the result.
    * :meth:`report_again` stores a new result and removes both files, for a
      command MEHO delivers again after it was reported.
    """

    def __init__(self, executed_dir: str | os.PathLike[str]) -> None:
        self._dir = Path(executed_dir)

    def _path(self, command_id: str) -> Path:
        return self._dir / f"{command_id}.json"

    def record(self, command_id: str) -> bool:
        """Atomically record *command_id* before execution.

        Returns ``True`` when this call created the marker (proceed to
        execute), ``False`` when it already existed (a duplicate delivery —
        never re-execute).
        """
        self._dir.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self._path(command_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        os.close(fd)
        return True

    def has(self, command_id: str) -> bool:
        """Whether *command_id* has been recorded (executed or in-flight)."""
        return self._path(command_id).exists()

    def store_result(self, command_id: str, result: RunnerResult) -> None:
        """Persist *result* for a recorded *command_id* (atomic overwrite)."""
        self._dir.mkdir(parents=True, exist_ok=True)
        final = self._path(command_id)
        tmp = final.with_suffix(final.suffix + _TMP_SUFFIX)
        tmp.write_text(result.model_dump_json(), encoding="utf-8")
        os.replace(tmp, final)

    def load_result(self, command_id: str) -> RunnerResult | None:
        """Return the stored result for *command_id*, or ``None`` for an empty marker.

        ``None`` says one thing only: the command was recorded, and no result
        was stored. Raises :class:`CommandStoreStateError` when the file is
        missing, cannot be read, or holds anything else than a result: the
        command may have run, so nobody may report it as interrupted.
        """
        try:
            raw = self._path(command_id).read_text(encoding="utf-8")
            return RunnerResult.model_validate_json(raw) if raw else None
        except (OSError, ValueError) as exc:
            # ``from None``: the text of a ValidationError holds the stored answer.
            raise CommandStoreStateError(
                f"unreadable result of a command: {type(exc).__name__}"
            ) from None

    def unreported(self) -> list[str]:
        """The recorded command ids whose result MEHO does not have yet, oldest first.

        Raises :class:`CommandStoreStateError` when the folder cannot be read:
        an empty list would say that nothing waits.
        """
        # Not ``exists()`` and ``glob()``: both read a folder without access as empty.
        try:
            names = set(os.listdir(self._dir))
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise CommandStoreStateError(
                f"unreadable command folder: {type(exc).__name__}"
            ) from exc
        ids = [name.removesuffix(".json") for name in names if name.endswith(".json")]
        waiting = [i for i in ids if f"{i}{_REPORTED_SUFFIX}" not in names]
        try:
            return sorted(waiting, key=lambda i: (self._path(i).stat().st_mtime, i))
        except OSError as exc:
            raise CommandStoreStateError(f"unreadable command file: {type(exc).__name__}") from exc

    def last_record_of_report(self, command_id: str, newest_seq: int) -> int:
        """The number of the last effect record in the report of *command_id*.

        The first call stores *newest_seq* and returns it. Each later call
        returns the stored number, so every try sends the same records. When
        MEHO says it already has the result, the runner then knows which
        records MEHO took with it.
        """
        path = self._records_path(command_id)
        try:
            return int(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            tmp = _tmp_of(path)
            tmp.write_text(str(newest_seq), encoding="utf-8")
            os.replace(tmp, path)
            return newest_seq
        except (OSError, ValueError) as exc:
            raise CommandStoreStateError(
                f"unreadable record number of a command report: {type(exc).__name__}"
            ) from exc

    def mark_reported(self, command_id: str) -> None:
        """Note that MEHO has the result of *command_id*, and drop the stored answer.

        The id itself stays recorded, so the command is still never run again.
        """
        self._reported_path(command_id).touch(mode=0o600)
        self._records_path(command_id).unlink(missing_ok=True)
        os.truncate(self._path(command_id), 0)
        self._forget_old()

    def is_reported(self, command_id: str) -> bool:
        """Whether MEHO already has a result of *command_id*."""
        try:
            self._reported_path(command_id).stat()
        except FileNotFoundError:
            return False
        return True

    def report_again(self, command_id: str, result: RunnerResult) -> None:
        """Make *result* wait for a report, although *command_id* was reported before."""
        self.store_result(command_id, result)
        self._records_path(command_id).unlink(missing_ok=True)
        self._reported_path(command_id).unlink(missing_ok=True)

    def _reported_path(self, command_id: str) -> Path:
        return self._dir / f"{command_id}{_REPORTED_SUFFIX}"

    def _records_path(self, command_id: str) -> Path:
        return self._dir / f"{command_id}{_RECORDS_SUFFIX}"

    def _forget_old(self) -> None:
        """Remove the files of commands reported more than a day ago."""
        oldest = time.time() - _REPORTED_KEEP_SECONDS
        for marker in self._dir.glob(f"*{_REPORTED_SUFFIX}"):
            if marker.stat().st_mtime < oldest:
                self._path(marker.stem).unlink(missing_ok=True)
                self._records_path(marker.stem).unlink(missing_ok=True)
                marker.unlink(missing_ok=True)
