"""Find the ``rke2`` program on a node -- one lookup for every RKE2 operation.

Where ``rke2`` lives depends on how RKE2 was installed (the install script at
https://get.rke2.io):

* the tarball install puts it in ``/usr/local/bin``, or in ``/opt/rke2/bin``
  when ``/usr/local`` is read-only or its own mount;
* the RPM install puts it in ``/usr/bin``;
* older MEHO code ran ``/var/lib/rancher/rke2/bin/rke2``, so that place stays
  on the list.

The lookup tries ``PATH`` first, then each known place. ``PATH`` alone is not
enough: sudo's ``PATH`` on RHEL has no ``/usr/local/bin``. The shell text is
POSIX ``sh``. MEHO sends every command as ``sh -c`` with the script as one
quoted word, so the login shell of the target does not matter.
"""

from __future__ import annotations

import shlex
from typing import Any

__all__ = [
    "RKE2_BIN_NOT_FOUND_EXIT",
    "RKE2_BIN_NOT_FOUND_MESSAGE",
    "RKE2_BIN_PLACES",
    "RKE2_FIND_SCRIPT",
    "RKE2_VERSION_SCRIPT",
    "command_not_found_message",
    "rke2_bin_missing",
    "rke2_command",
]

#: The places the lookup checks after ``PATH``, in this order.
RKE2_BIN_PLACES: tuple[str, ...] = (
    "/usr/local/bin/rke2",
    "/opt/rke2/bin/rke2",
    "/usr/bin/rke2",
    "/var/lib/rancher/rke2/bin/rke2",
)

#: The exit status of :func:`rke2_command` when ``rke2`` is in no known place
#: (the shell's own "command not found" status).
RKE2_BIN_NOT_FOUND_EXIT: int = 127

#: The plain error for a node without ``rke2``. It names every place looked in.
RKE2_BIN_NOT_FOUND_MESSAGE: str = (
    "the rke2 program was not found on this node; MEHO looked on PATH and in "
    + ", ".join(RKE2_BIN_PLACES)
)

#: Sets ``RKE2_BIN`` to the first ``rke2`` found, or to "" when there is none.
RKE2_FIND_SCRIPT: str = (
    "RKE2_BIN=$(command -v rke2 2>/dev/null || true); "
    'if [ -z "$RKE2_BIN" ]; then for p in '
    + " ".join(shlex.quote(place) for place in RKE2_BIN_PLACES)
    + '; do if [ -x "$p" ]; then RKE2_BIN=$p; break; fi; done; fi'
)

#: Prints ``--version`` of the first ``rke2`` that answers: the one on ``PATH``,
#: then each known place. Prints nothing when none answers. Never fails: an
#: agent node without the program is still a reachable node.
RKE2_VERSION_SCRIPT: str = (
    'for p in "$(command -v rke2 2>/dev/null)" '
    + " ".join(shlex.quote(place) for place in RKE2_BIN_PLACES)
    + '; do if [ -x "$p" ] && "$p" --version 2>/dev/null; then break; fi; done'
)


def rke2_command(*args: str) -> str:
    """Return shell text that finds ``rke2`` and runs it with *args*.

    When ``rke2`` is in no known place, the text prints
    :data:`RKE2_BIN_NOT_FOUND_MESSAGE` on stderr and exits
    :data:`RKE2_BIN_NOT_FOUND_EXIT`. Each argument is quoted.

    Examples
    --------

    >>> rke2_command("etcd-snapshot", "list").endswith('"$RKE2_BIN" etcd-snapshot list')
    True
    """
    quoted = " ".join(shlex.quote(arg) for arg in args)
    return (
        f"{RKE2_FIND_SCRIPT}; "
        f'if [ -z "$RKE2_BIN" ]; then echo {shlex.quote(RKE2_BIN_NOT_FOUND_MESSAGE)} >&2; '
        f"exit {RKE2_BIN_NOT_FOUND_EXIT}; fi; "
        f'"$RKE2_BIN" {quoted}'
    )


def rke2_bin_missing(proc: Any) -> bool:
    """Return ``True`` when the :func:`rke2_command` lookup found no ``rke2``.

    Exit 127 alone is not enough: a missing ``sudo`` or ``sh`` also exits 127.
    So the lookup's own message must be on stderr too.
    """
    stderr = getattr(proc, "stderr", "")
    return (
        getattr(proc, "exit_status", None) == RKE2_BIN_NOT_FOUND_EXIT
        and isinstance(stderr, str)
        and RKE2_BIN_NOT_FOUND_MESSAGE in stderr
    )


def command_not_found_message(*, with_sudo: bool) -> str:
    """The plain error for an exit 127 that is not a missing ``rke2``."""
    message = (
        "the command on the node ended with exit 127 (a command was not found), "
        "and the rke2 lookup did not report a missing rke2"
    )
    if with_sudo:
        message += "; check that sudo is installed on the node"
    return message
