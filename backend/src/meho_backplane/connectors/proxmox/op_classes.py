# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The marks the Proxmox connector declares for its own operations.

See :mod:`meho_backplane.op_classes`.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Final

from meho_backplane.op_classes import (
    declare_credential_capable,
    declare_credential_check,
    declare_hidden_stored_param,
    declare_op_classes,
    declare_per_call_approval,
)

# The raw write can reach any path of the Proxmox API, also the ones that
# set a password or make an API token. So every call waits for a person,
# and no standing grant, agent grant or run approval covers it.
declare_credential_capable(("proxmox.api.write",))

# The read of the paths whose answer can hold a secret. Its row declares the
# credential read, so every call waits for a person, the broadcast shows only
# a count and the flight recorder keeps no body. proxmox.api.get refuses
# these paths (check_api_get_path in ops.py). It can read any file inside a
# guest, so no standing grant, agent grant or run approval covers it.
declare_op_classes(credential_read=("proxmox.api.get_secret",))
declare_per_call_approval(("proxmox.api.get_secret",))

#: The guest agent reads of a QEMU VM whose answer holds no file content, no
#: command output and no secret: ``nodes/<node>/qemu/<vmid>/agent/<read>``.
#: Every other read under ``agent`` is refused by ``proxmox.api.get`` and
#: handled by ``proxmox.api.get_secret`` (which waits for a person on every
#: call), for example ``file-read`` (a file inside the guest). Both
#: operations refuse ``exec-status``, ``file-restore/list`` and
#: ``file-restore/download`` (``STATE_CHANGING_READS`` in ``ops.py``).
PLAIN_AGENT_READS: Final[frozenset[str]] = frozenset(
    {
        "get-fsinfo",
        "get-host-name",
        "get-memory-block-info",
        "get-memory-blocks",
        "get-osinfo",
        "get-time",
        "get-timezone",
        "get-users",
        "get-vcpus",
        "info",
        "network-get-interfaces",
    }
)

#: A path with one of these segments opens a console or a tunnel into a
#: guest or a node.
_CONSOLE_SEGMENTS: Final[frozenset[str]] = frozenset(
    {"mtunnelwebsocket", "spiceproxy", "termproxy", "vncproxy", "vncwebsocket"}
)

#: Paths, as segments, whose answer can hold a secret value: the API data of
#: an ACME DNS plugin, the secrets and headers of a webhook, the login of an
#: IPAM, DNS or metric server, the keys of an auth realm and the
#: subscription key. ``*`` is one segment of any value. A path that starts
#: with one of them waits.
_SECRET_PATHS: Final[tuple[tuple[str, ...], ...]] = (
    ("access", "domains", "*"),
    ("cluster", "acme", "plugins"),
    ("cluster", "metrics", "server"),
    ("cluster", "notifications", "endpoints", "webhook"),
    ("cluster", "sdn", "dns"),
    ("cluster", "sdn", "ipams"),
    ("nodes", "*", "subscription"),
    ("nodes", "*", "vzdump", "extractconfig"),
)

#: Proxmox-specific query keys that carry a session or console ticket
#: (for example on ``vncwebsocket`` and ``mtunnelwebsocket``). Shared by
#: the approval card builder and the encrypted handoff trigger.
PROXMOX_SECRET_QUERY_KEYS: Final[frozenset[str]] = frozenset({"ticket", "vncticket"})

#: Answer when a call carries a Proxmox ticket query param and the install
#: has no encrypted approval hand-off key.
TICKET_HANDOFF_KEY_REFUSAL: Final[str] = (
    "MEHO cannot keep this request: MEHO keeps a Proxmox ticket query only in the "
    "encrypted hand-off, and the hand-off needs a key. Set "
    "APPROVAL_HANDOFF_ENCRYPTION_KEY on the MEHO server (in the Helm chart: "
    "approvalHandoff), then send the call again."
)


def _contains_proxmox_ticket_key(value: Any) -> bool:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if (
                isinstance(key, str)
                and key.lower() in PROXMOX_SECRET_QUERY_KEYS
                and item is not None
            ):
                return True
            if _contains_proxmox_ticket_key(item):
                return True
        return False
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(_contains_proxmox_ticket_key(item) for item in value)
    return False


def query_holds_proxmox_ticket(params: Mapping[str, Any]) -> bool:
    """True when *params* carry a non-null ``ticket`` or ``vncticket`` under ``query``."""
    return _contains_proxmox_ticket_key(params.get("query"))


#: Local storage scans under ``nodes/<node>/scan/<kind>`` that do not connect
#: to a caller-chosen remote host. Every other path under ``nodes/<node>/scan``
#: (including ``nfs``, ``cifs``, ``pbs``, ``iscsi``, ``nvmeof``, ``glusterfs``,
#: deeper paths, and unknown future scan types) waits for a person.
PLAIN_SCAN_READS: Final[frozenset[str]] = frozenset({"lvm", "lvmthin", "usb", "zfs"})

#: Paths, as segments, where the node itself sends a request to an address
#: the caller puts in the query: the metadata of a URL (``url``), OCI registry
#: tags (``reference``), and the directory of an ACME CA (``directory``).
#: Storage scans under ``nodes/<node>/scan/...`` are gated fail-closed by
#: :data:`PLAIN_SCAN_READS`.
_CALLER_ADDRESS_PATHS: Final[tuple[tuple[str, ...], ...]] = (
    ("cluster", "acme", "meta"),
    ("cluster", "acme", "tos"),
    ("nodes", "*", "query-url-metadata"),
    ("nodes", "*", "query-oci-repo-tags"),
)


def _starts_with(segments: list[str], prefix: tuple[str, ...]) -> bool:
    if len(segments) < len(prefix):
        return False
    return all(want in ("*", got) for want, got in zip(prefix, segments, strict=False))


def _scans_remote_or_unknown(segments: list[str]) -> bool:
    """True for ``nodes/<node>/scan/...`` paths outside local :data:`PLAIN_SCAN_READS`."""
    if not _starts_with(segments, ("nodes", "*", "scan")):
        return False
    if len(segments) == 3:
        return False
    return len(segments) > 4 or segments[3] not in PLAIN_SCAN_READS


def _reads_from_guest(segments: list[str]) -> bool:
    """True for a read inside a guest: a guest agent read, cloud-init or a file restore."""
    if _starts_with(segments, ("nodes", "*", "qemu", "*", "agent")):
        return len(segments) > 6 or (len(segments) == 6 and segments[5] not in PLAIN_AGENT_READS)
    if _starts_with(segments, ("nodes", "*", "qemu", "*", "cloudinit")):
        return True
    return _starts_with(segments, ("nodes", "*", "storage", "*", "file-restore"))


def _segments(params: Mapping[str, Any]) -> list[str] | None:
    """The path of *params* in lower-case segments, or ``None`` when MEHO cannot read it.

    MEHO cannot read a path that is not text, is empty, or has an empty,
    ``.``, or ``..`` segment. One ``/`` at the end is dropped.
    """
    path = params.get("path")
    if not isinstance(path, str) or not path:
        return None
    segments = path.lower().split("/")
    if segments[-1] == "":
        segments.pop()
    if any(segment in ("", ".", "..") for segment in segments):
        return None
    return segments


def path_reads_guest_or_secret(params: Mapping[str, Any]) -> bool:
    """True when the ``proxmox.api.get`` call in *params* can return a secret.

    That is a read from inside a guest (a guest agent read other than
    :data:`PLAIN_AGENT_READS`, the cloud-init data of a VM, a file from a
    backup), a console or tunnel path, or a path of :data:`_SECRET_PATHS`.
    The path is compared in lower case. A path MEHO cannot read counts too:
    it is not text, or it has an empty, ``.``, or ``..`` segment.
    """
    segments = _segments(params)
    if segments is None:
        return True
    if any(segment in _CONSOLE_SEGMENTS for segment in segments):
        return True
    if _reads_from_guest(segments):
        return True
    return any(_starts_with(segments, prefix) for prefix in _SECRET_PATHS)


def path_waits_for_a_person(params: Mapping[str, Any]) -> bool:
    """True when the ``proxmox.api.get`` call in *params* waits for a person.

    A path of :func:`path_reads_guest_or_secret`, a non-local storage scan
    under ``nodes/<node>/scan/...`` (anything outside :data:`PLAIN_SCAN_READS`),
    or a path of :data:`_CALLER_ADDRESS_PATHS`, where the node sends a request
    to an address the caller chooses. A path MEHO cannot read waits too.
    """
    if path_reads_guest_or_secret(params):
        return True
    segments = _segments(params)
    if segments is None:
        return True
    if _scans_remote_or_unknown(segments):
        return True
    return any(_starts_with(segments, prefix) for prefix in _CALLER_ADDRESS_PATHS)


# proxmox.api.get refuses the secret and guest-reading paths before any
# request is sent (check_api_get_path in ops.py); those belong to
# proxmox.api.get_secret. This check stays on proxmox.api.get so paths where
# the node fetches a caller-chosen address still wait for a person, and as a
# second line for sensors and paths MEHO cannot read.
declare_credential_check("proxmox.api.get", path_waits_for_a_person)
declare_hidden_stored_param(
    "proxmox.api.get_secret",
    "query",
    query_holds_proxmox_ticket,
    refusal=TICKET_HANDOFF_KEY_REFUSAL,
)
declare_hidden_stored_param(
    "proxmox.api.get",
    "query",
    query_holds_proxmox_ticket,
    refusal=TICKET_HANDOFF_KEY_REFUSAL,
)
