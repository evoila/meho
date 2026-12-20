# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""File-content read verbs for :class:`LinuxSshConnector` (#3360).

Two ``safe`` reads over an operator-named, allow-list-confined path:

* ``linux.file.read`` (group ``file``) -- ``head -c``-capped read of an
  allow-listed config / log / sentinel file. Returns a flat scalar dict
  ``{path, content, truncated, size_bytes, exists}``; the content is
  capped by the handler (the JSONFlux reducer only spills set-shaped
  payloads, so a flat dict is never reduced -- an uncapped read would
  ship an arbitrary blob into agent context).
* ``linux.log.tail`` (group ``log``) -- ``tail -n <lines>`` of an
  allow-listed log file. Returns ``{rows, total, path}``; the row list
  spills to a ``result_query`` handle above threshold.

Both check the operator-named path with :func:`confine_read_path` (the
bind9 ``ensure_path_under_root`` mold) *before* constructing any command,
and ``shlex.quote`` the confined path into a fixed command shape. No
operator value reaches the shell unquoted; a traversal attempt is
rejected before the host is touched.

Then both run one command that opens the file once, reports the path of
the file it opened (``readlink /proc/self/fd/3``, symlinks followed)
and reads from that same open file. The path is reported as one line of
hex digits, so a path that itself holds line breaks or marker text is
still one line and is decoded whole; a decoded path with a control
character is refused. The handler runs :func:`confine_read_path` again
on the reported path and returns the content only when it passes. Path
and content come from one open file, so a symlink under an allowed root
cannot point the read at a file outside the allowed roots or at a key
file, and a change of the path or of a parent directory after the open
cannot swap in another file.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.linux.ops import (
    DEFAULT_FILE_READ_BYTES,
    DEFAULT_TAIL_LINES,
    MAX_FILE_READ_BYTES,
    MAX_TAIL_LINES,
    SSH_TRANSPORT_NOTE,
    LinuxOp,
    PathConfinementError,
    confine_read_path,
    normalise_json_rows,
)

if TYPE_CHECKING:
    from meho_backplane.connectors.linux.connector import LinuxSshConnector, Target

__all__ = [
    "CONTENT_MARKER",
    "FILE_OPS",
    "MISSING_MARKER",
    "UNREADABLE_MARKER",
    "LinuxFileReadError",
    "ReadOutput",
    "build_file_read_command",
    "build_log_tail_command",
    "linux_file_read",
    "linux_log_tail",
    "parse_read_output",
]

#: Sentinel the read command prints when the confined path does not
#: exist -- distinguishing "file absent" (the first-boot sentinel was
#: never written) from "file present but empty" honestly.
MISSING_MARKER: str = "===MEHO_FILE_MISSING==="

#: Sentinel the read command prints when the file exists but could not be
#: opened for reading. Nothing was read, so there is no path to check.
UNREADABLE_MARKER: str = "===MEHO_FILE_UNREADABLE==="

#: Exit status of the ``file.read`` command when the opened path is a folder.
_FOLDER_EXIT: int = 20

#: Exit status of the ``file.read`` command when ``head`` failed on the open file.
_READ_FAILED_EXIT: int = 21

#: The reasons the ``file.read`` command prints after the ``UNREADABLE_MARKER``.
_NOT_OPENED_KINDS: tuple[str, ...] = ("permission_denied", "read_failed")

#: The most characters of the host's error line that an error names.
_HOST_ERROR_CAP: int = 200


class LinuxFileReadError(RuntimeError):
    """``linux.file.read`` could not read the file.

    The message starts with ``permission_denied`` when the login may not
    open the file or search its folder, ``not_a_file`` for a folder, else
    ``read_failed`` (also for a read that fails after the open). Then
    comes the host's error line, cut short. The dispatcher turns it into a
    connector error, so a failed read never looks like an empty file.
    """


#: Separates the opened file's path and size from the content in the
#: read command's single-round-trip output.
CONTENT_MARKER: str = "===MEHO_CONTENT==="


def _bounded_max_bytes(raw: Any) -> int:
    """Return the validated content byte budget (default + hard cap)."""
    if raw is None:
        return DEFAULT_FILE_READ_BYTES
    value = int(raw)
    if value < 1:
        raise ValueError("max_bytes must be >= 1")
    return min(value, MAX_FILE_READ_BYTES)


def _bounded_lines(raw: Any) -> int:
    """Return the validated tail line budget (default + hard cap)."""
    if raw is None:
        return DEFAULT_TAIL_LINES
    value = int(raw)
    if value < 1:
        raise ValueError("lines must be >= 1")
    return min(value, MAX_TAIL_LINES)


def _opened_file_command(confined_path: str, reader: str) -> str:
    """Build the one command that opens *confined_path*, reports it and reads it.

    Prints the ``MISSING_MARKER`` when nothing exists at the path (also
    for a symlink whose target is gone). Otherwise the shell opens the
    file once (``3<``) and, on that open file: prints the path the kernel
    reports for it (``readlink /proc/self/fd/3``, every symlink followed)
    as one line of hex digits (``od -An -v -tx1``, so a path with line
    breaks or marker text in it cannot pose as the size line, the
    marker or the content), its size (``stat -L``), the
    ``CONTENT_MARKER``, and then the output of *reader* on the same open
    file (``<&3``). When the open fails the ``UNREADABLE_MARKER`` is
    printed instead.

    The handler checks the reported path and returns the content only
    when it passes. Path and content come from the same open file, so
    there is no second lookup of the path that a change of the path or
    of a parent directory could redirect. *confined_path* is already
    checked by :func:`confine_read_path` and is ``shlex.quote``d here;
    *reader* is a fixed command with numeric arguments only.
    """
    quoted = shlex.quote(confined_path)
    return (
        f"if [ ! -e {quoted} ]; then printf '%s\\n' {shlex.quote(MISSING_MARKER)}; exit 0; fi; "
        f"{{ readlink /proc/self/fd/3 | od -An -v -tx1 | tr -d ' \\n'; echo; "
        f"stat -L -c %s /proc/self/fd/3 2>/dev/null || echo -1; "
        f"printf '%s\\n' {shlex.quote(CONTENT_MARKER)}; "
        f"{reader} <&3 2>/dev/null; true; }} 2>/dev/null 3<{quoted} "
        f"|| printf '%s\\n' {shlex.quote(UNREADABLE_MARKER)}"
    )


def build_file_read_command(confined_path: str, max_bytes: int) -> str:
    """Build the fixed single-round-trip ``file.read`` command.

    Like :func:`_opened_file_command` with ``head -c <max_bytes>`` as the
    reader, with three differences:

    * The command opens the path first. Only when the open fails does it
      ask the host why, with ``head -c 0`` in the C locale. The
      ``MISSING_MARKER`` is printed only when the host's own answer is
      "No such file or directory". Any other answer (no right to search
      a folder, a name that is too long, a part of the path that is not a
      folder) is not called missing.
    * After the path and size lines, a folder ends the command with exit
      ``20``, and a failed ``head`` ends it with exit ``21``. Its error
      line stays on stderr. So the handler checks the reported path
      first and then sees why the content is not there.
    * When the open fails for another reason, the line after the
      ``UNREADABLE_MARKER`` says why: ``permission_denied`` when the host
      answered "Permission denied", else ``read_failed``. The host's
      answer is the last line on stderr.

    *max_bytes* is an ``int`` (bounded by :func:`_bounded_max_bytes`), so
    it is interpolated as a number -- no operator string reaches the shell.
    """
    quoted = shlex.quote(confined_path)
    return (
        f"{{ readlink /proc/self/fd/3 | od -An -v -tx1 | tr -d ' \\n'; echo; "
        f"stat -L -c %s /proc/self/fd/3 2>/dev/null || echo -1; "
        f"printf '%s\\n' {shlex.quote(CONTENT_MARKER)}; "
        f"if [ -d /proc/self/fd/3 ]; then exit {_FOLDER_EXIT}; fi; "
        f"head -c {int(max_bytes)} <&3 || exit {_READ_FAILED_EXIT}; }} 3<{quoted} "
        f'|| {{ e="$(LC_ALL=C head -c 0 -- {quoted} 2>&1 >/dev/null)"; case "$e" in '
        f"*'No such file or directory'*) printf '%s\\n' {shlex.quote(MISSING_MARKER)}; exit 0;; "
        "*'Permission denied'*) k=permission_denied;; *) k=read_failed;; esac; "
        "printf '%s\\n' \"$e\" >&2; "
        f"printf '%s\\n%s\\n' {shlex.quote(UNREADABLE_MARKER)} \"$k\"; }}"
    )


def build_log_tail_command(confined_path: str, lines: int) -> str:
    """Build the fixed single-round-trip ``log.tail`` command.

    See :func:`_opened_file_command`; the reader is ``tail -n <lines>``.
    """
    return _opened_file_command(confined_path, f"tail -n {int(lines)}")


@dataclass(frozen=True)
class ReadOutput:
    """The parsed output of the read command.

    ``exists`` is ``False`` when the ``MISSING_MARKER`` was printed.
    ``real_path`` is the path of the opened file as the host reported it,
    or ``None`` when nothing was opened (missing or unreadable file);
    then ``content`` is empty and ``size_bytes`` is ``None``.
    """

    exists: bool
    real_path: str | None
    size_bytes: int | None
    content: str


def _decode_reported_path(hex_line: str, confined_path: str) -> str:
    """Decode the hex path line, or raise when it is not one clean path.

    The line is the bytes of ``readlink``'s output in hex, including its
    trailing newline. Anything that is not hex, not UTF-8, or that holds
    a control character after the one trailing newline is removed (a
    line break in the path, for example) raises
    :class:`PathConfinementError`.
    """
    try:
        raw = bytes.fromhex(hex_line)
        if not raw.endswith(b"\n"):
            raise ValueError("no trailing newline")
        real_path = raw[:-1].decode("utf-8")
    except ValueError as exc:
        raise PathConfinementError(
            f"could not tell which file was opened for {confined_path!r}"
        ) from exc
    if not real_path or any(ord(char) < 0x20 or ord(char) == 0x7F for char in real_path):
        raise PathConfinementError(f"the file opened for {confined_path!r} has an unclear path")
    return real_path


def parse_read_output(stdout: str, confined_path: str) -> ReadOutput:
    """Parse the read command's output, or raise when it is unclear.

    After the markers, the output is the reported path as one hex line,
    the size line, the ``CONTENT_MARKER`` line and the content. Anything
    else (no marker, a missing or extra line before it, a path that is
    not clean hex or holds a control character) raises
    :class:`PathConfinementError`: content without a clear path is never
    returned. A ``stat`` failure (``-1``) leaves ``size_bytes=None``.
    """
    if stdout.startswith(MISSING_MARKER):
        return ReadOutput(exists=False, real_path=None, size_bytes=None, content="")
    if stdout.startswith(UNREADABLE_MARKER):
        return ReadOutput(exists=True, real_path=None, size_bytes=None, content="")

    marker_at = stdout.find(CONTENT_MARKER)
    header_lines = stdout[:marker_at].split("\n") if marker_at != -1 else []
    if len(header_lines) != 3 or header_lines[2] != "" or not header_lines[0]:
        raise PathConfinementError(f"could not tell which file was opened for {confined_path!r}")
    hex_line, size_line, _ = header_lines
    real_path = _decode_reported_path(hex_line, confined_path)

    content = stdout[marker_at + len(CONTENT_MARKER) :]
    content = content[1:] if content.startswith("\n") else content

    size_bytes: int | None
    try:
        parsed = int(size_line)
        size_bytes = parsed if parsed >= 0 else None
    except ValueError:
        size_bytes = None
    return ReadOutput(exists=True, real_path=real_path, size_bytes=size_bytes, content=content)


async def _read_opened_file(
    connector: LinuxSshConnector,
    target: Target,
    cmd: str,
    confined_path: str,
    operator: Operator | None,
) -> ReadOutput:
    """Run the read command and return its output once the opened file passed the check.

    The path the host reports for the opened file goes through
    :func:`confine_read_path`, so the file that is returned is the file
    that was checked. A file deleted while it was open (the kernel marks
    its path ``(deleted)``), an error exit or an unclear answer raise
    :class:`PathConfinementError`, and the content never leaves this
    function.
    """
    proc = await connector._run_command(target, cmd, operator=operator)
    if getattr(proc, "exit_status", 0) != 0:
        raise PathConfinementError(f"the read of {confined_path!r} did not finish cleanly")
    stdout = getattr(proc, "stdout", None)
    output = parse_read_output(stdout if isinstance(stdout, str) else "", confined_path)
    _check_opened_path(output, confined_path)
    return output


def _check_opened_path(output: ReadOutput, confined_path: str) -> None:
    """Refuse a reported path that was deleted or lies outside the allowed roots."""
    if output.real_path is not None:
        if output.real_path.endswith(" (deleted)"):
            raise PathConfinementError(f"the file opened for {confined_path!r} was deleted")
        confine_read_path(output.real_path)


def _last_line(stderr: str) -> str:
    """Return the last non-empty line of *stderr*, spaces squeezed, cut short."""
    lines = [" ".join(line.split()) for line in stderr.splitlines()]
    return next((line for line in reversed(lines) if line), "")[:_HOST_ERROR_CAP]


_NOT_READ_DETAIL: dict[str, str] = {
    "not_a_file": "It is a folder.",
    "permission_denied": "The login may not open it or search its folder.",
    "read_failed": "The host could not read it.",
}


def _not_read_message(kind: str, confined_path: str, stderr: Any) -> str:
    """Build the error text of a file that exists but was not read."""
    host_line = _last_line(stderr if isinstance(stderr, str) else "")
    message = f"{kind}: could not read {confined_path!r}. {_NOT_READ_DETAIL[kind]}"
    return f"{message} {host_line}" if host_line else message


async def _read_file(
    connector: LinuxSshConnector,
    target: Target,
    cmd: str,
    confined_path: str,
    operator: Operator | None,
) -> ReadOutput:
    """Run the ``file.read`` command; return the output of a file that was read.

    The reported path is checked first, as in :func:`_read_opened_file`.
    Then a folder, a failed ``head`` or a failed open raise
    :class:`LinuxFileReadError`, so partial content never leaves this
    function. A missing file returns ``exists=False``.
    """
    proc = await connector._run_command(target, cmd, operator=operator)
    exit_status = getattr(proc, "exit_status", 0)
    if exit_status not in (0, _FOLDER_EXIT, _READ_FAILED_EXIT):
        raise PathConfinementError(f"the read of {confined_path!r} did not finish cleanly")
    stdout = getattr(proc, "stdout", None)
    text = stdout if isinstance(stdout, str) else ""
    output = parse_read_output(text, confined_path)
    _check_opened_path(output, confined_path)
    stderr = getattr(proc, "stderr", None)
    if exit_status != 0:
        if output.real_path is None:
            raise PathConfinementError(f"the read of {confined_path!r} did not finish cleanly")
        kind = "not_a_file" if exit_status == _FOLDER_EXIT else "read_failed"
        raise LinuxFileReadError(_not_read_message(kind, confined_path, stderr))
    if output.exists and output.real_path is None:
        lines = text.split("\n")
        kind = lines[1] if len(lines) > 1 and lines[1] in _NOT_OPENED_KINDS else "read_failed"
        raise LinuxFileReadError(_not_read_message(kind, confined_path, stderr))
    return output


def _is_zero_length_pseudo_read(output: ReadOutput) -> bool:
    """Return ``True`` when a ``/proc`` or ``/sys`` file read back with no content.

    These files always report size 0, so empty content is not "the file
    is empty": the kernel gave nothing (an unused feature, a missing
    privilege). An empty regular file is not marked; its ``size_bytes`` is 0.
    """
    path = output.real_path
    return bool(
        path is not None
        and output.content == ""
        and (path.startswith("/proc/") or path.startswith("/sys/"))
    )


async def linux_file_read(
    connector: LinuxSshConnector,
    target: Target,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``linux.file.read`` -- read an allow-listed file's content.

    Confines the operator-named ``path`` under the read-root allow-list
    (traversal rejected before any SSH), then runs one command that opens
    the file, reports the path of the opened file and ``head -c``-caps its
    content at ``max_bytes`` (default 64 KiB, hard cap 1 MiB). The content
    is returned only when the reported path passes the same check. Returns a scalar dict;
    a missing file is reported with ``exists=False`` rather than an error,
    so a missing first-boot sentinel is a legible day-0 signal. A file the
    login may not read, a folder, or a read that fails raises
    :class:`LinuxFileReadError` with the host's error line; an empty file
    answers with empty content.
    """
    confined = confine_read_path(params["path"])
    max_bytes = _bounded_max_bytes(params.get("max_bytes"))
    cmd = build_file_read_command(confined, max_bytes)
    output = await _read_file(connector, target, cmd, confined, operator)
    if output.size_bytes is not None:
        truncated = output.size_bytes > max_bytes
    else:
        truncated = len(output.content.encode("utf-8", "replace")) >= max_bytes
    return {
        "path": confined,
        "content": output.content,
        "truncated": truncated if output.real_path is not None else False,
        "size_bytes": output.size_bytes,
        "exists": output.exists,
        "zero_length": _is_zero_length_pseudo_read(output),
    }


async def linux_log_tail(
    connector: LinuxSshConnector,
    target: Target,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``linux.log.tail`` -- tail an allow-listed log file.

    Confines the operator-named ``path`` under the read-root allow-list,
    then runs one command that opens the file, reports the path of the
    opened file and runs ``tail -n <lines>`` (default 200, hard cap 10000)
    on it. The rows are returned only when the reported path passes the
    same check. Returns
    ``{rows, total, path}``; a missing file gives no rows. The row list
    spills to a ``result_query`` handle above the JSONFlux threshold.
    """
    confined = confine_read_path(params["path"])
    lines = _bounded_lines(params.get("lines"))
    cmd = build_log_tail_command(confined, lines)
    output = await _read_opened_file(connector, target, cmd, confined, operator)
    return {**normalise_json_rows(_log_rows(output.content)), "path": confined}


def _log_rows(content: str) -> list[str]:
    """The lines of *content* as ``tail`` counts them: split at each new line only.

    A carriage return right before a new line is taken off. Any other
    line mark (a carriage return alone, a form feed, a Unicode line mark)
    stays inside its row, so a value that holds one is not cut in two
    rows; the line rule of the redaction reads a carriage return alone as
    the start of a line.
    """
    rows = content.split("\n")
    if rows[-1] == "":
        rows.pop()
    return [row[:-1] if row.endswith("\r") else row for row in rows]


_FILE_READ_OP = LinuxOp(
    op_id="linux.file.read",
    handler_attr="file_read",
    summary="Read an allow-listed config/log/sentinel file's content (byte-capped).",
    description=(
        "Reads the content of a single file whose path is confined under "
        "the read-root allow-list (``/etc``, ``/var/log``, ``/var/lib``, "
        "``/run``, plus a few named ``/proc`` and ``/sys`` files such as "
        "``/proc/meminfo``); a path outside every root, or one using ``..`` "
        "traversal, is rejected before any SSH command runs, with "
        "``error_code: path_not_allowed`` and the allowed folders in "
        "``allowed_folders``. The path of the "
        "file the host opened (symlinks followed) must pass the same check, "
        "and files that hold keys, tokens or password hashes are refused. "
        "Content is capped at ``max_bytes`` (default 65536, hard cap "
        "1048576) via ``head -c``. Returns ``{path, content, truncated, "
        "size_bytes, exists, zero_length}``; ``zero_length`` is true when a "
        "``/proc`` or ``/sys`` file read back with no content (those always "
        "report size 0, so it is the kernel's empty answer, not an empty file; "
        "an empty regular file has ``size_bytes=0`` and ``zero_length=false``); "
        "a missing file reports ``exists=false`` "
        "with empty content rather than erroring, so a first-boot "
        "completion sentinel that was never written is a legible signal. "
        "A file the login may not read, a path under a folder the login may "
        "not search, a folder, or a read that fails is an error "
        "(``permission_denied``, ``not_a_file`` or ``read_failed``) with the "
        "host's error line; it never answers with empty content."
    ),
    parameter_schema={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Absolute path to read, confined under the read-root "
                    "allow-list. Traversal outside a root is rejected."
                ),
            },
            "max_bytes": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_FILE_READ_BYTES,
                "description": "Content byte cap (default 65536).",
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    response_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
            "truncated": {"type": "boolean"},
            "size_bytes": {"type": ["integer", "null"]},
            "exists": {"type": "boolean"},
            "zero_length": {"type": "boolean"},
        },
        "required": ["path", "content", "truncated", "exists"],
        "additionalProperties": True,
    },
    group_key="file",
    tags=("read-only", "file", "linux"),
    safety_level="safe",
    requires_approval=False,
    llm_instructions={
        "when_to_use": (
            "Call to read the content of an allow-listed config, log, or "
            "sentinel file -- most decisively the first-boot completion "
            "sentinel a Tools-less appliance writes (present = the guest "
            "came up; missing = the run declared ready while first-boot "
            "aborted). " + SSH_TRANSPORT_NOTE
        ),
        "parameter_hints": {
            "path": "Absolute path under an allowed read root.",
            "max_bytes": "Optional content cap; defaults to 65536.",
        },
        "output_shape": (
            "Flat dict ``{path, content, truncated, size_bytes, exists, zero_length}``. "
            "``exists=false`` means the file was absent; ``zero_length=true`` means "
            "a ``/proc`` or ``/sys`` file gave no content. A file the login may "
            "not read, or a folder, is an error, not empty content."
        ),
    },
    effect="read",
    deletes=False,
    cannot_be_undone=False,
    runs_caller_code=False,
    turns_off_safeguard=False,
    interrupts_service=False,
    credential="none",
    changes_rights=False,
    caller_address=False,
)


_LOG_TAIL_OP = LinuxOp(
    op_id="linux.log.tail",
    handler_attr="log_tail",
    summary="Tail the last N lines of an allow-listed log file.",
    description=(
        "Runs ``tail -n <lines>`` (default 200, hard cap 10000) over a log "
        "file whose path is confined under the read-root allow-list; a path "
        "outside every root, or using ``..`` traversal, is rejected before "
        "any SSH command runs. The path of the file the host opened (symlinks "
        "followed) must pass the same check, and files that hold keys, "
        "tokens or password hashes are refused. Returns ``{rows, total, path}`` where each "
        "row is one log line. Above the JSONFlux threshold (50 rows / 4 KB) "
        "the rows spill to a handle paged with "
        "``result_query(handle_id, offset, limit)``."
    ),
    parameter_schema={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "minLength": 1,
                "description": ("Absolute log path, confined under the read-root allow-list."),
            },
            "lines": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_TAIL_LINES,
                "description": "Number of trailing lines (default 200).",
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    response_schema={
        "type": "object",
        "properties": {
            "rows": {"type": "array", "items": {"type": "string"}},
            "total": {"type": "integer"},
            "path": {"type": "string"},
        },
        "required": ["rows", "total"],
        "additionalProperties": True,
    },
    group_key="log",
    tags=("read-only", "log", "linux"),
    safety_level="safe",
    requires_approval=False,
    llm_instructions={
        "when_to_use": (
            "Call to see WHY a first-boot or service log ends the way it "
            "does -- tail the first-boot log to read the last error before a "
            "``set -euo pipefail`` script aborted (a missing NIC, an "
            "unresolvable package mirror, a red config-validate). " + SSH_TRANSPORT_NOTE
        ),
        "parameter_hints": {
            "path": "Absolute log path under an allowed read root.",
            "lines": "Optional line count; defaults to 200.",
        },
        "output_shape": (
            "``{rows, total, path}``; rows are log lines, oldest first. "
            "Large tails spill to a ``result_query`` handle."
        ),
    },
    effect="read",
    deletes=False,
    cannot_be_undone=False,
    runs_caller_code=False,
    turns_off_safeguard=False,
    interrupts_service=False,
    credential="none",
    changes_rights=False,
    caller_address=False,
)


#: The file-content read tier composed onto ``LINUX_OPS``.
FILE_OPS: tuple[LinuxOp, ...] = (_FILE_READ_OP, _LOG_TAIL_OP)
