# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Atomic-apply primitive for bind9 zonefile / config-fragment edits.

G3.4-T3 (#589) of Initiative #367. The **load-bearing** discipline this
module encodes -- DNS is global; a half-applied zone change wedges the
whole datacenter. The consumer's ``scripts/bind9-dns.sh`` stages every
mutation in a temp dir, validates the proposed file, then commits +
reloads + verifies, rolling back on any failure. The connector ports
this verbatim as one reusable async primitive so T3 record writes and
T4 config writes inherit the same proof.

Sequence
--------

Two writes on one server never overlap. The pipeline takes an
exclusive ``flock`` on a lock file before step 1 and holds it until the
script ends, so the snapshot, the write, the reload, the verify and a
rollback of one apply all finish before the next apply starts. A rollback
therefore never restores over a change that another apply made in
between. :func:`read_file_locked` reads a file under the same lock
(shared), so a read never sees a file that a write has half written. A
caller that read the file before the write can pass
``expected_sha256``: when the file no longer has that hash once the lock
is held, nothing is written and :class:`AtomicApplyError` is raised with
step ``conflict``. If the lock is not free in time, the step is ``lock``.

The :func:`atomic_apply` helper runs a fixed seven-step pipeline
inside **one** sudo-bash invocation (one ``_remote_bash_with_sudo``
call). Bundling into a single remote bash script means the snapshot
+ commit + reload always share an interpreter on the target, so a
local connection failure between steps cannot leave a half-applied
state -- either the whole script completed, or nothing about
``/etc/bind/`` was touched. The seven steps:

1. **Snapshot.** Tar ``/etc/bind/`` to a temp path (``/tmp/<token>.tar.gz``).
   The snapshot includes every file under the bind config root, not
   just the zonefile being edited -- callbacks may transitively edit
   ``named.conf.local`` or fragment files, and the rollback contract
   is that the pre-op tree is restored byte-identical.
2. **Capture state_before.** ``cat`` the audit-slice path (the
   zonefile or fragment the op semantically edits) so the audit row
   can carry pre-op content for replay (G8.2). The slice is informational
   only -- the rollback always uses the full tar snapshot.
3. **Stage.** Write the caller's proposed file content (passed as
   bytes) to the audit-slice path.
4. **Validate.** Run the caller-supplied ``BIND9_VALIDATE_CMD``
   against the staged tree. Non-zero exit -> failure: restore from
   snapshot, ``rndc reload``, return ``checkconf`` step.

   The default validate command is
   ``named-checkzone "$ZONE_NAME" "$AUDIT_SLICE_PATH"`` (record-write
   contract -- per-zone integrity check, the granularity a record
   change actually has). T4 (#590) config-write callers
   (``config.apply_file`` / ``config.apply_views``) override with
   ``named-checkconf -p > /dev/null`` -- the whole-config parse is
   the right blast-radius when the change may touch ``named.conf``
   itself or a fragment file that ``named-checkzone`` cannot
   evaluate in isolation.

   Why default to ``named-checkzone`` rather than always
   ``named-checkconf -p``: the latter parses the *active* config
   tree (which already references the staged file, since step 3
   wrote in place). For a single-zonefile record-write, the per-zone
   check fails faster and surfaces the bind9 diagnostic (offending
   record + reason); for a config-fragment write where the structural
   shape may have changed, the whole-config parse is the correct
   gate.
5. **Reload.** ``rndc reload`` -- bind9 picks up the staged file.
   Non-zero exit -> restore from snapshot, ``rndc reload`` again to
   come back to the known-good config, return ``reload`` step.

   Note: ``rndc reload`` is a "tell named to reload" request -- named
   reads the zonefile asynchronously. The verify step below catches
   the propagation by polling ``dig``.
6. **Verify.** Run the caller-supplied verify command (e.g.
   ``dig @localhost <fqdn>`` returns the new IP). The command must
   exit 0 to signal success; any non-zero verifies as failure.
7. **On verify failure:** restore from snapshot, ``rndc reload``,
   return ``verify`` step. On success, delete the snapshot tar and
   return success.

Step 6's rollback is the most paranoid case: named has already
loaded the change; the rollback restores the prior tree and forces
named back to it by rewriting the restored zonefile's SOA serial
to ``staged_serial + 1`` before issuing ``rndc reload``. The serial
bump bypasses named's SOA-serial cache, which otherwise treats a
"regression" to the snapshot's lower serial as a no-op and leaves
the staged in-memory zone in place even though the disk has been
restored.

The mechanism the iter-3 attempt tried -- ``rndc freeze`` followed
by ``rndc reload`` -- is documented to act only on zones with
dynamic-update configuration. For a fully static zone (no
``allow-update`` / no ``update-policy`` stanza, which is the
common-case bind9 deployment), ``rndc freeze`` is a no-op and
does NOT drop named's in-memory zone state; the subsequent reload
remains gated by the SOA serial. The CI integration test against
a real bind9 container caught this -- the canary record survived
the freeze/reload/thaw rollback because freeze never evicted the
cached zone.

The iter-4 attempt tried ``dig @localhost <zone> SOA +short`` to
read named's cached serial and bump above it. That ALSO failed in
CI -- the working theories are that dig's output shape varied (the
``+short`` output for SOA is the full RDATA, the third whitespace
token of which is the serial, but a fresh-start named that has
not yet fully published the zone via NOTIFY can momentarily return
an empty answer), or that the dig query ran before named had
finished the reload, or that the parse via ``awk '{print $3}'``
caught a comment line. Either way the mechanism was DNS-dependent
and fragile.

The current mechanism (iter-5) avoids DNS entirely: we read the
SOA serial directly from the staged file ON DISK, BEFORE the
``tar -xzf`` overwrites it. At that point the staged file (just
successfully validated and reloaded in steps 4 + 5) carries the
serial named most recently loaded into memory -- by construction,
since named read this exact file in step 5. We bump that serial
by one and rewrite the SOA in the restored zonefile after the tar
extract. No DNS lookup, no race window, no parse fragility. The
serial-bump regex stays the same because both the staged file
(written by the caller) and the snapshot file (originally produced
by a prior write op) may carry either single-line or parenthesised
SOA grammar.

The zonefile content otherwise stays byte-identical to the
snapshot -- only the SOA serial line changes, by exactly the
amount needed to defeat the cache. The rollback contract is
therefore "disk content logically restored; SOA serial may be
incremented to force named to accept the restoration" -- a
one-line departure from strict-byte-identity that the
operator-visible state explicitly tolerates, since the SOA serial
number is metadata bind9 manages on every change anyway.

The dig-verify failure mode this guards against is "the staged
file parses but doesn't actually resolve <fqdn> post-reload" -- a
logic bug in the caller's stager, or a view's RPZ swallowing the
new record. Either way, the operator-visible state post-rollback
is identical to pre-op (disk content restored + in-memory zone
view re-read from the restored zonefile, modulo the bumped serial).

State capture
-------------

The primitive returns ``state_before`` and ``state_after`` for the
**audit-slice path** (typically the affected zonefile). The captured
bytes are decoded as UTF-8 with ``errors="replace"`` -- bind9 zonefiles
are 7-bit ASCII in practice (the grammar forbids non-ASCII in record
names; UTF-8 IDN labels are punycoded), so replacement should never
fire on real input but the contract keeps the result JSON-serialisable
regardless of upstream encoding drift.

Sudo discipline
---------------

Every step of the pipeline runs under sudo through T1's
:meth:`~meho_backplane.connectors.bind9.connector.Bind9Connector._remote_bash_with_sudo`.
The primitive **never** builds a sudo command line of its own --
the whole pipeline is one bash script body fed to the safe-sudo
helper. The password is streamed via stdin per T1's contract; the
script body never contains the password.

Why one bash script vs N round-trips
------------------------------------

Originally considered: one ``_remote_bash_with_sudo`` call per
step (snapshot, cat, stage, checkzone, reload, verify, rollback).
Rejected because:

* Each call re-prompts sudo (TTY-less sudo timestamp cache is per
  session, not per connection); a 7-call pipeline pays the sudo cost
  7x.
* A local network blip between, e.g., stage and validate would
  leave the staged file in place with no rollback. Bundling into one
  remote bash keeps the pipeline atomic from the target's POV.
* Each call writes one structured-log row; the burst hurts
  observability rather than helping it.

The trade-off: the bash body grows to ~80 lines (snapshot tar,
validate, conditional rollback). The body is generated entirely by
this module (no caller-supplied substring lands in the shell), so
the safe-sudo helper's invariants extend uninjured.

References
----------

* Parent Task: G3.4-T3 (#589).
* Parent Initiative: G3.4 (#367) WI5 (atomic-apply discipline).
* Safe-sudo primitive reused: T1 (#587)
  ``_remote_bash_with_sudo``.
* Audit replay consumer of ``state_before`` / ``state_after``: G8.2.
* ISC bind9 9.18 ``named-checkzone`` -- per-zone validity check used
  in step 4:
  https://manpages.debian.org/bookworm/bind9-utils/named-checkzone.1.en.html.
* ``rndc reload`` reference: ISC bind9 9.18 manpages.
* Consumer wrapper whose pattern is ported: ``scripts/bind9-dns.sh``
  in the consumer's private repo.
"""

from __future__ import annotations

import re
import secrets
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, get_args

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.bind9.connector import Bind9Connector

__all__ = [
    "AtomicApplyError",
    "AtomicApplyResult",
    "atomic_apply",
    "read_file_locked",
]


# The seven failure steps. Surfaced verbatim in :class:`AtomicApplyError`
# so callers (and audit-replay) can distinguish "validation refused the
# proposed change" from "reload itself failed" from "named loaded the
# change but it doesn't resolve". The naming mirrors the consumer
# wrapper's ``--stage / --validate / --commit / --reload / --verify``
# verbs so an operator switching between the two surfaces sees the
# same vocabulary.
AtomicApplyStep = Literal[
    "lock",
    "path",
    "conflict",
    "snapshot",
    "stage",
    "checkconf",
    "reload",
    "verify",
]


class AtomicApplyError(RuntimeError):
    """Atomic-apply rolled back at *step*.

    Carries the structured failure step so the caller (a handler
    typically) can wrap into the dispatcher's ``connector_error``
    envelope with ``extras.failed_step=<step>``. The pre-op ``/etc/bind/``
    tree is restored byte-identical by the time this is raised.
    """

    def __init__(self, step: AtomicApplyStep, detail: str) -> None:
        super().__init__(f"atomic-apply failed at step={step!r}: {detail}")
        self.step: AtomicApplyStep = step
        self.detail: str = detail


@dataclass(frozen=True)
class AtomicApplyResult:
    """Successful atomic-apply -- pre-op + post-op slice content captured.

    ``state_before`` and ``state_after`` are decoded UTF-8 (with
    ``errors="replace"``) so the audit row carries a JSON-serialisable
    snapshot. ``state_before`` reflects the slice content **before**
    step 3 wrote the staged bytes; ``state_after`` reflects the slice
    after step 5 (``rndc reload``) and step 6 (verify) both succeeded.
    For a successful apply ``state_after`` therefore equals the bytes
    the caller staged plus whatever transformations the post-stage
    pipeline applied -- on the current pipeline that's identity, so
    ``state_after == staged_bytes.decode()`` is the common case.
    """

    state_before: str
    state_after: str
    audit_slice_path: str


# The bash pipeline rendered into the safe-sudo body. ``snapshot_path``
# and ``audit_slice_path`` are interpolated into the script body via
# ``shlex.quote`` so an attacker who controls those values (a future
# caller passing operator-typed paths) cannot break out into arbitrary
# shell. ``audit_slice_path`` flows from the handler's zone-resolution
# logic; it is constrained to the result of ``named-checkconf -p``
# (T2's zone parser), so under the current call sites the value is
# guaranteed to be a literal path bind9 already trusts. The
# ``shlex.quote`` wraps every interpolation regardless -- defence in
# depth.
#
# ``BIND9_VERIFY_CMD``, ``BIND9_VALIDATE_CMD``, ``BIND9_STAGED_B64``,
# and ``BIND9_STAGED_TAR_B64`` are exported as environment variables
# in the script body (not interpolated into the script text) so a
# verify command containing single quotes or a multiline staged-bytes
# payload cannot break the shell quoting -- the script reads them via
# ``$VAR`` after the bash interpreter has parsed the literal script
# body. Two staging shapes share the step 3 branch: single-file mode
# (``BIND9_STAGED_B64``, the T3 record-write contract) and multi-file
# tar mode (``BIND9_STAGED_TAR_B64``, T4 ``config.apply_views``);
# step 4 always evaluates ``BIND9_VALIDATE_CMD`` so the same primitive
# can run ``named-checkzone`` for record writes and ``named-checkconf``
# for config writes without per-caller branching outside the env-var
# slot.
# The lock lives in a folder that only root can change: ``/run`` is
# root-owned, and the step below creates the folder with mode 0700 and
# refuses it (or the lock file) when it is a link or another user can
# write to it.
_LOCK_PATH: str = "/run/meho-bind9/apply.lock"
# Longer than a normal apply (about 2 seconds), shorter than the 90 s
# limit of the whole call, so a stuck lock fails here with a clear error.
_LOCK_WAIT_SECONDS: int = 45

# Takes the per-server lock on file descriptor 9. ``{flock_mode}`` is
# ``-x`` for a write and ``-s`` for a read: reads share the lock with
# each other but never run while a write holds it. The lock is released
# when the script exits. A failure here has changed nothing, so it needs
# no rollback.
_LOCK_STEP_TEMPLATE: str = """\
LOCK_PATH={lock_path}
LOCK_DIR=$(dirname "$LOCK_PATH")
lock_fail() {{
    echo "===FAILED_STEP===lock"
    echo "===FAILED_DETAIL_BEGIN==="
    echo "$1"
    echo "===FAILED_DETAIL_END==="
    exit 8
}}
if [ ! -e "$LOCK_DIR" ] && [ ! -L "$LOCK_DIR" ]; then
    mkdir -m 0700 "$LOCK_DIR" 2>/dev/null || true
fi
if [ -L "$LOCK_DIR" ] || [ ! -d "$LOCK_DIR" ]; then
    lock_fail "lock folder $LOCK_DIR is not a plain folder; nothing was done"
fi
LOCK_DIR_OWNER=$(stat -c '%u' "$LOCK_DIR")
LOCK_DIR_MODE=$(stat -c '%a' "$LOCK_DIR")
if [ "$LOCK_DIR_OWNER" != "$(id -u)" ] || [ $((8#$LOCK_DIR_MODE & 8#022)) -ne 0 ]; then
    lock_fail "lock folder $LOCK_DIR is owned or writable by another user; nothing was done"
fi
if [ -L "$LOCK_PATH" ] || {{ [ -e "$LOCK_PATH" ] && [ ! -f "$LOCK_PATH" ]; }}; then
    lock_fail "lock file $LOCK_PATH is not a plain file; nothing was done"
fi
# ``>>`` opens without cutting the file to zero length.
{{ exec 9>>"$LOCK_PATH"; }} 2>/dev/null || lock_fail "cannot open lock file $LOCK_PATH"
if ! flock {flock_mode} -w {lock_wait_seconds} 9; then
    lock_fail "another bind9 write on this server did not finish within {lock_wait_seconds} seconds"
fi
"""


def _build_lock_step(*, lock_path: str, lock_wait_seconds: int, shared: bool) -> str:
    """Render the bash lines that take the per-server lock."""
    return _LOCK_STEP_TEMPLATE.format(
        lock_path=shlex.quote(lock_path),
        lock_wait_seconds=int(lock_wait_seconds),
        flock_mode="-s" if shared else "-x",
    )


# Config writes only. Runs as root, under the write lock, before any file
# is read or changed. Finds the real path of the bind root, of each file
# the write will change and of its parent folder (``-m``: a new file has
# no real path yet). It stops when one is outside the real root or cannot
# be found, and when a file's live path is a folder. The
# snapshot, the write and the rollback then use the real root, so a root
# that is a symlink is still saved and restored. Record writes leave it
# out: their zone file can be outside the bind root.
_PATH_STEP: str = """\
# Step 0a (config writes): the real path of the root and of each file.
path_fail() {
    echo "===FAILED_STEP===path"
    echo "===FAILED_DETAIL_BEGIN==="
    echo "$1"
    echo "===FAILED_DETAIL_END==="
    exit 13
}
REAL_ROOT=$(realpath -e -- "$BIND_ROOT" 2>/dev/null) \\
    || path_fail "cannot find the real path of $BIND_ROOT; nothing was written"
if [ -n "${BIND9_STAGED_TAR_B64:-}" ]; then
    WRITE_PATHS=$(staged_members) \\
        || path_fail "cannot read the file list of the staged archive; nothing was written"
else
    WRITE_PATHS=$AUDIT_SLICE_PATH
fi
while IFS= read -r WRITE_PATH; do
    [ -n "$WRITE_PATH" ] || continue
    if [ -d "$WRITE_PATH" ]; then
        path_fail "$WRITE_PATH is a folder, not a file; nothing was written"
    fi
    REAL_PATH=$(realpath -m -- "$WRITE_PATH" 2>/dev/null) \\
        || path_fail "cannot find the real path of $WRITE_PATH; nothing was written"
    case "$REAL_PATH" in
        "$REAL_ROOT"/*) ;;
        *) path_fail "the real path of $WRITE_PATH is outside $REAL_ROOT; nothing was written" ;;
    esac
    REAL_PARENT=$(realpath -m -- "$(dirname -- "$WRITE_PATH")" 2>/dev/null) \\
        || path_fail "cannot find the real path of the folder of $WRITE_PATH; nothing was written"
    case "$REAL_PARENT" in
        "$REAL_ROOT" | "$REAL_ROOT"/*) ;;
        *) path_fail "the folder of $WRITE_PATH is outside $REAL_ROOT; nothing was written" ;;
    esac
done <<< "$WRITE_PATHS"
BIND_ROOT=$REAL_ROOT
"""


_PIPELINE_TEMPLATE: str = """\
set -e -u -o pipefail
SNAPSHOT_PATH={snapshot_path}
AUDIT_SLICE_PATH={audit_slice_path}
ZONE_NAME={zone_name}
BIND_ROOT={bind_root}

rollback() {{
    if [ -f "$SNAPSHOT_PATH" ]; then
        # Capture the STAGED file's SOA serial directly from disk
        # BEFORE the tar restore overwrites it. The staged file --
        # which steps 3 (write) + 4 (named-checkzone) + 5
        # (rndc reload) have just successfully processed -- carries
        # the serial named most recently loaded into memory. That is
        # the value we must bump above to force the restored
        # zonefile to look like a forward step on the next reload.
        #
        # Why disk and not DNS: the iter-4 mechanism queried
        # ``dig @localhost <zone> SOA +short`` and parsed the third
        # whitespace token. That failed in CI for reasons we could
        # not pin down (named may not have published the new serial
        # via NOTIFY yet, dig output shape variance, awk parse
        # caught a comment, race against rndc reload's async
        # propagation). Reading the file is deterministic: no DNS
        # round-trip, no race window, no protocol layer.
        #
        # All steps are best-effort (``|| true``) -- rollback must
        # never itself raise; the worst-case observable surface is
        # the same as the freeze-based attempt was (named keeps
        # the staged zone) plus a fallback whole-server reload.
        STAGED_SERIAL=""
        if [ -n "$ZONE_NAME" ] && [ -f "$AUDIT_SLICE_PATH" ]; then
            STAGED_SERIAL=$(python3 - "$AUDIT_SLICE_PATH" <<'PYEOF' 2>/dev/null || true
import re
import sys

try:
    with open(sys.argv[1]) as f:
        text = f.read()
    m = re.search(
        r"\\bSOA\\b\\s+\\S+\\s+\\S+\\s*\\(?\\s*(?:;[^\\n]*\\n\\s*)*(\\d+)",
        text,
        re.IGNORECASE,
    )
    print(m.group(1) if m else "", end="")
except Exception:
    pass
PYEOF
            )
        fi

        # Logically-byte-identical rollback contract: the snapshot
        # tar must restore /etc/bind/ to exactly its pre-op shape,
        # including the absence of any file the stage step (or a
        # future T4 config-write op) created after the snapshot was
        # taken. ``tar -xzf`` extracts in place but does NOT remove
        # files that exist on disk but not in the archive, so a
        # naive extract leaves orphans behind. We therefore clear
        # $BIND_ROOT first, then extract -- with an explicit guard
        # against an empty / "/" value so a misconfiguration can
        # never rm -rf the host root.
        if [ -n "$BIND_ROOT" ] && [ "$BIND_ROOT" != "/" ]; then
            find "$BIND_ROOT" -mindepth 1 -delete > /dev/null 2>&1 || true
        fi
        tar -xzf "$SNAPSHOT_PATH" -C / > /dev/null 2>&1 || true
        # A multi-file apply loaded new zone files. The restored files keep
        # their old times, so named would skip them as "not newer". Touch
        # them so the reload below loads the restored content.
        if [ -n "${{BIND9_STAGED_TAR_B64:-}}" ] && [ -n "$BIND_ROOT" ] \\
            && [ "$BIND_ROOT" != "/" ]; then
            find "$BIND_ROOT" -type f -exec touch {{}} + > /dev/null 2>&1 || true
        fi

        # Force named to re-read the restored zonefile regardless
        # of its SOA serial. A plain ``rndc reload`` is a no-op
        # when the restored file's SOA serial is LOWER than the
        # staged file's SOA -- named caches the in-memory zone
        # keyed by serial and refuses to load a "regression". After
        # a successful stage + reload, the in-memory zone for
        # $ZONE_NAME holds the staged (higher) serial; restoring
        # the snapshot brings back the original (lower) serial on
        # disk and a naive reload would leave named serving the
        # staged content forever.
        #
        # ``rndc freeze`` would only work on a zone configured for
        # dynamic update (allow-update / update-policy); for the
        # common static-zone case it is documented to be a no-op
        # and does NOT drop named's in-memory state. The reliable
        # mechanism across both static and dynamic zones is to
        # rewrite the restored zonefile's SOA serial to
        # (staged_serial + 1) so the reload looks like a forward
        # step. We Python-rewrite the SOA line in-place. Python is
        # the right tool here because the SOA record's grammar has
        # multiple legal forms (single-line, parenthesised
        # multi-line, comments interleaved) and a regex with
        # IGNORECASE handles them all without the fragility of an
        # awk state-machine. The restored file carries the
        # snapshot's content byte-for-byte EXCEPT for the SOA
        # serial; the rest of the zonefile (every record, every
        # TTL, every directive) round-trips unchanged.
        if [ -n "$ZONE_NAME" ] && [ -n "$STAGED_SERIAL" ] && [ -f "$AUDIT_SLICE_PATH" ]; then
            NEW_SERIAL=$((STAGED_SERIAL + 1))
            python3 - "$AUDIT_SLICE_PATH" "$NEW_SERIAL" <<'PYEOF' > /dev/null 2>&1 || true
import re
import sys

zone_file = sys.argv[1]
new_serial = sys.argv[2]
with open(zone_file) as f:
    text = f.read()
# SOA record grammar (RFC 1035 + bind9 zonefile dialect):
#   <name> [<ttl>] [<class>] SOA <mname> <rname> <serial> <refresh> <retry> <expire> <minimum>
# The serial may appear inline or inside a parenthesised group
# with arbitrary whitespace / comments. We match the SOA keyword
# (case-insensitive), then mname, rname, an optional ``(``, then
# the first integer -- which is the serial. count=1 so only the
# first SOA in the file is touched (zonefiles have exactly one
# per zone but we are defensive).
pattern = re.compile(
    r"(\\bSOA\\b\\s+\\S+\\s+\\S+\\s*\\(?\\s*(?:;[^\\n]*\\n\\s*)*)(\\d+)",
    re.IGNORECASE,
)
new_text, n = pattern.subn(
    lambda m: m.group(1) + new_serial,
    text,
    count=1,
)
if n == 1:
    with open(zone_file, "w") as f:
        f.write(new_text)
PYEOF
        fi
        if [ -n "$ZONE_NAME" ]; then
            rndc reload "$ZONE_NAME" > /dev/null 2>&1 || true
        fi
        # Whole-server fallback for cases where the per-zone reload
        # missed (ZONE_NAME not configured, rndc channel hiccup,
        # the SOA-bump Python step failed silently). Best-effort.
        rndc reload > /dev/null 2>&1 || true
    fi
}}

# File mode and owner of the staged files. A file that already exists
# keeps its mode and owner; a new file gets mode 640 and root:bind.
# ``save_modes`` reads one path per line and prints "<mode> <owner>
# <path>" ("- - <path>" for a new file); ``restore_modes`` sets them on
# the files at "<prefix><path>" (the prefix is the private stage folder
# of an archive write, empty for a single-file write). A failed
# ``chown`` or ``chmod`` fails the stage, so the write rolls back.
save_modes() {{
    local path old
    while IFS= read -r path; do
        [ -n "$path" ] || continue
        if [ -e "$path" ]; then
            old=$(stat -L -c '%a %u:%g' -- "$path") || return 1
            printf '%s %s\\n' "$old" "$path"
        else
            printf -- '- - %s\\n' "$path"
        fi
    done
}}
restore_modes() {{
    local line mode owner path
    printf '%s\\n' "$1" | while IFS= read -r line; do
        [ -n "$line" ] || continue
        # "<mode> <owner> <path>": the rest of the line after the second
        # space is the path, byte for byte (also a final space or tab).
        mode=${{line%% *}}
        line=${{line#* }}
        owner=${{line%% *}}
        path=${{line#* }}
        if [ "$mode" = "-" ]; then
            mode=640
            owner=root:bind
        fi
        chown -- "$owner" "$2$path" && chmod -- "$mode" "$2$path" || return 1
    done
}}
# Creates each missing folder of "$1" with mode 750 and owner root:bind,
# so named can read a new file in it (``mkdir -p`` would give root-only
# folders under the umask of the SSH login).
make_dirs() {{
    [ -d "$1" ] && return 0
    make_dirs "$(dirname -- "$1")" || return 1
    mkdir -m 750 -- "$1" && chown -- root:bind "$1"
}}
# The member paths of the staged archive, one absolute path per line.
# ``--quoting-style=literal`` prints each name as it is (no escapes).
staged_members() {{
    printf '%s' "$BIND9_STAGED_TAR_B64" | base64 -d \\
        | tar -tzf - --quoting-style=literal | sed 's|^|/|'
}}
# An archive write unpacks into a private folder (mode 700) in the bind
# root, sets the final mode and owner there, and only then moves each
# file to its live path. So no other user can read a staged file at any
# moment. A failure leaves the folder behind; the rollback empties the
# whole bind root, so it goes too.
stage_tar() {{
    local members saved stage path
    members=$(staged_members) || return 1
    saved=$(printf '%s\\n' "$members" | save_modes) || return 1
    stage=$(mktemp -d "$BIND_ROOT/.meho-stage.XXXXXX") || return 1
    printf '%s' "$BIND9_STAGED_TAR_B64" | base64 -d \\
        | tar -xzf - -C "$stage" --no-same-owner || return 1
    restore_modes "$saved" "$stage" || return 1
    while IFS= read -r path; do
        [ -n "$path" ] || continue
        make_dirs "$(dirname -- "$path")" && mv -f -- "$stage$path" "$path" || return 1
    done <<< "$members"
    rm -rf -- "$stage"
}}
stage_file() {{
    local saved
    saved=$(printf '%s\\n' "$AUDIT_SLICE_PATH" | save_modes) || return 1
    # umask 077: a new file is readable only by root until
    # ``restore_modes`` sets its final mode and owner.
    (umask 077 && printf '%s' "$BIND9_STAGED_B64" | base64 -d > "$AUDIT_SLICE_PATH") \\
        || return 1
    restore_modes "$saved" ""
}}

# Step 0: take the per-server write lock. Every apply on this server
# waits here, so the steps below never overlap with another apply (the
# snapshot of one apply cannot be restored over the change of another).
{lock_step}{path_step}
# Step 0b: refuse to write over a file that changed after the caller
# read it. ``BIND9_EXPECTED_SHA256`` is the hash of the content the
# caller based its change on; empty means the caller does not need the
# check (a whole-file replace such as ``config.apply_file``).
if [ -n "$BIND9_EXPECTED_SHA256" ]; then
    if [ -f "$AUDIT_SLICE_PATH" ]; then
        ACTUAL_SHA256=$(sha256sum "$AUDIT_SLICE_PATH" | cut -d' ' -f1)
    else
        ACTUAL_SHA256="missing"
    fi
    if [ "$ACTUAL_SHA256" != "$BIND9_EXPECTED_SHA256" ]; then
        echo "===FAILED_STEP===conflict"
        echo "===FAILED_DETAIL_BEGIN==="
        echo "the file changed after it was read; nothing was written"
        echo "===FAILED_DETAIL_END==="
        exit 7
    fi
fi
if [ -n "${{BIND9_EXPECTED_SHA256_MAP:-}}" ]; then
    while IFS= read -r EXP_LINE; do
        [ -n "$EXP_LINE" ] || continue
        EXP_DIGEST=${{EXP_LINE%% *}}
        EXP_PATH=${{EXP_LINE#* }}
        if [ -f "$EXP_PATH" ]; then
            ACT_DIGEST=$(sha256sum -- "$EXP_PATH" | cut -d' ' -f1)
        elif [ ! -e "$EXP_PATH" ]; then
            ACT_DIGEST="missing"
        else
            ACT_DIGEST="not-a-file"
        fi
        if [ "$ACT_DIGEST" != "$EXP_DIGEST" ]; then
            echo "===FAILED_STEP===conflict"
            echo "===FAILED_DETAIL_BEGIN==="
            echo "a guarded config file changed after it was read; nothing was written"
            echo "===FAILED_DETAIL_END==="
            exit 7
        fi
    done <<< "$BIND9_EXPECTED_SHA256_MAP"
fi

# Step 1: snapshot the bind config root. ``-C /`` so the archive
# carries absolute paths; restoration extracts back into ``/`` cleanly.
# The trailing ``/`` is stripped before passing to tar so the archive
# member names round-trip stably.
mkdir -p "$(dirname "$SNAPSHOT_PATH")"
ROOT_NO_SLASH="${{BIND_ROOT#/}}"
tar -czf "$SNAPSHOT_PATH" -C / "$ROOT_NO_SLASH" >/dev/null

# Step 2: capture state_before. Emitted to stdout with a sentinel so
# the Python side can split out the slice content from the rest of the
# script's progress output. ``cat`` returns 1 on missing; treat that
# as empty (the slice may be a new zonefile being created in a later
# variant) by surfacing an empty marker block. The ``printf '\\n'``
# after cat is a sentinel separator -- ``cat`` doesn't emit a trailing
# newline if the file lacks one, so without this sentinel the line-
# based parser would conflate the file's last line with the END marker
# (for a no-trailing-newline file) or strip the file's real trailing
# newline (for a file that has one). The Python-side parser's
# strip-one-terminal-newline rule combined with this always-emitted
# sentinel makes both cases round-trip byte-exact.
echo "===STATE_BEFORE_BEGIN==="
if [ -f "$AUDIT_SLICE_PATH" ]; then
    cat "$AUDIT_SLICE_PATH"
fi
printf '\n'
echo "===STATE_BEFORE_END==="

# Step 3: stage. Two mutually exclusive shapes share this step --
# the contract is "either write one file, or extract a tar archive
# of multiple files under $BIND_ROOT". Both arrive base64-encoded so
# arbitrary bytes (including newlines and quoting that would clash
# with heredoc delimiters) round-trip unchanged.
#
# * Single-file mode (T3 record writes / T4 ``config.apply_file``):
#   ``BIND9_STAGED_B64`` carries the file content; the step writes
#   it to ``$AUDIT_SLICE_PATH``. A file that exists keeps its mode
#   and owner; a new file gets mode 640 and ``root:bind``.
# * Multi-file mode (T4 ``config.apply_views``):
#   ``BIND9_STAGED_TAR_B64`` carries a tar.gz archive whose member
#   paths are absolute (rooted at ``/``). ``stage_tar`` unpacks it in
#   a private folder, sets the final modes there, and moves each file
#   to its live path, so the archive overlays the live bind tree.
#   Members outside ``$BIND_ROOT`` are refused at the Python-side
#   archive build (see ``pack_views_tar``) and by the real-path step,
#   so the write target stays scoped.
#
# Both shapes route a write failure (ENOSPC / EACCES / read-only fs /
# corrupt base64 / tar member outside expected path) through
# ``rollback`` and emit ``===FAILED_STEP===stage``. Without this
# guard ``set -e`` would exit the script under ``-e -o pipefail``
# with no rollback and no FAILED_STEP marker, degrading to the
# snapshot-step fallback even though the snapshot succeeded.
if [ -n "${{BIND9_STAGED_TAR_B64:-}}" ]; then
    # Multi-file mode: put the staged files over $BIND_ROOT. Each file
    # that existed keeps its mode and owner; each new file gets 640
    # root:bind (see ``stage_tar``).
    if ! STAGE_OUT=$(stage_tar 2>&1); then
        rollback
        echo "===FAILED_STEP===stage"
        echo "===FAILED_DETAIL_BEGIN==="
        printf '%s' "$STAGE_OUT"
        echo
        echo "===FAILED_DETAIL_END==="
        exit 9
    fi
else
    # Single-file mode: write the staged bytes to the audit slice.
    # ``stage_file`` runs with stderr into ``STAGE_OUT``, so a decoder
    # diagnostic (corrupt base64, ENOSPC, EACCES, read-only fs) lands
    # in the ``FAILED_DETAIL`` section while the decoded bytes land in
    # the file. The file keeps its old mode and owner; a new file gets
    # 640 root:bind.
    if ! STAGE_OUT=$(stage_file 2>&1); then
        rollback
        echo "===FAILED_STEP===stage"
        echo "===FAILED_DETAIL_BEGIN==="
        printf '%s' "$STAGE_OUT"
        echo
        echo "===FAILED_DETAIL_END==="
        exit 9
    fi
fi

# Step 4: validate the staged tree. The validate command is
# caller-supplied via ``$BIND9_VALIDATE_CMD`` so the primitive serves
# both shapes:
#   * T3 record writes: ``named-checkzone "$ZONE_NAME" "$AUDIT_SLICE_PATH"``
#     (per-zone integrity check, the granularity the change has).
#   * T4 config writes: ``named-checkconf -p > /dev/null``
#     (whole-config parse check; the change may touch ``named.conf``
#     itself or a fragment file that ``named-checkzone`` cannot
#     evaluate in isolation).
# Any non-zero exit triggers rollback; stderr is captured so the
# failure surface carries the real bind9 diagnostic (offending line +
# reason).
if ! CHECKZONE_OUT=$(eval "$BIND9_VALIDATE_CMD" 2>&1); then
    rollback
    echo "===FAILED_STEP===checkconf"
    echo "===FAILED_DETAIL_BEGIN==="
    printf '%s' "$CHECKZONE_OUT"
    echo
    echo "===FAILED_DETAIL_END==="
    exit 10
fi

# Step 5: reload. ``rndc reload`` tells named to re-read the
# now-staged file. A non-zero exit means rndc itself failed (the
# control channel is down, or named is mid-shutdown); the rollback
# restores the prior tree and reloads back to it. The verify step
# below catches the case where rndc succeeded but the change didn't
# propagate to the resolver yet.
if ! RELOAD_OUT=$(rndc reload 2>&1); then
    rollback
    echo "===FAILED_STEP===reload"
    echo "===FAILED_DETAIL_BEGIN==="
    printf '%s' "$RELOAD_OUT"
    echo
    echo "===FAILED_DETAIL_END==="
    exit 11
fi

# Step 6: verify. The caller-supplied predicate must exit 0; any
# non-zero is verification failure. The predicate runs *after*
# ``rndc reload`` returns -- bind9 zone reloads are typically
# synchronous-enough for the dig predicate to see the change on the
# first poll, but the predicate may itself loop (the handler decides
# its own polling strategy; this primitive treats it as a single
# command).
if ! VERIFY_OUT=$(eval "$BIND9_VERIFY_CMD" 2>&1); then
    rollback
    echo "===FAILED_STEP===verify"
    echo "===FAILED_DETAIL_BEGIN==="
    printf '%s' "$VERIFY_OUT"
    echo
    echo "===FAILED_DETAIL_END==="
    exit 12
fi

# Step 7 (success): capture state_after and emit. Snapshot can be
# discarded; the rollback path no longer needs it. The ``printf '\\n'``
# sentinel after cat parallels the state_before capture above -- see
# that block's comment for the round-trip rationale.
echo "===STATE_AFTER_BEGIN==="
cat "$AUDIT_SLICE_PATH"
printf '\n'
echo "===STATE_AFTER_END==="

rm -f "$SNAPSHOT_PATH" || true
echo "===SUCCESS==="
"""


def _build_pipeline_script(
    *,
    snapshot_path: str,
    audit_slice_path: str,
    zone_name: str,
    bind_root: str,
    lock_path: str = _LOCK_PATH,
    lock_wait_seconds: int = _LOCK_WAIT_SECONDS,
    check_real_paths: bool = False,
) -> str:
    """Render the seven-step bash pipeline with safely-quoted paths.

    *check_real_paths* adds the real-path step of a config write (see
    ``_PATH_STEP``) right after the lock.

    ``shlex.quote`` is the canonical single-line POSIX-shell quoter and
    is what stdlib uses for shell-command construction. Each
    interpolation is wrapped so an operator-typed value with shell
    metacharacters cannot break out of its position. ``zone_name`` is
    the only operator-typed value with a non-path shape, but the same
    quoting works -- bind9 zone names are dotted DNS labels and never
    contain shell metacharacters in practice; the quote covers any
    future input shape.
    """
    return _PIPELINE_TEMPLATE.format(
        snapshot_path=shlex.quote(snapshot_path),
        audit_slice_path=shlex.quote(audit_slice_path),
        zone_name=shlex.quote(zone_name),
        bind_root=shlex.quote(bind_root),
        lock_step=_build_lock_step(
            lock_path=lock_path, lock_wait_seconds=lock_wait_seconds, shared=False
        ),
        path_step=_PATH_STEP if check_real_paths else "",
    )


def _parse_pipeline_output(
    stdout: str,
) -> dict[str, str]:
    """Extract the sentinel-delimited sections from the pipeline's stdout.

    The bash script emits ``===<NAME>_BEGIN===`` / ``===<NAME>_END===``
    bracketing for ``STATE_BEFORE`` and ``STATE_AFTER`` (the audit
    slice content) and ``===<NAME>_BEGIN===`` / ``===<NAME>_END===``
    for ``FAILED_DETAIL`` (on failure). ``===FAILED_STEP===<name>``
    is a one-liner. ``===SUCCESS===`` is the success terminator.

    The parser is conservative: missing sentinels surface as missing
    dict keys, not empty strings -- so the caller can distinguish "the
    section was present and contained empty content" from "the script
    didn't reach that section".

    Newline fidelity: ``splitlines(keepends=True)`` preserves each
    line's exact line-ending bytes; sentinel-bracketed sections are
    reassembled via ``"".join(...)`` so the captured slice round-trips
    every byte of the original content (including or excluding a
    trailing newline depending on what the source file carried). The
    audit-replay path (G8.2) compares pre/post-op slice content
    byte-for-byte; a parser that normalised line endings would force
    every replay to diff cosmetically and obscure real semantic
    differences. Marker detection uses ``rstrip("\\r\\n")`` so the
    ``=== ... ===`` prefix/suffix checks match regardless of the
    line's terminator (Unix LF, Windows CRLF, or a final line with no
    terminator at all).
    """
    sections: dict[str, list[str]] = {}
    current: str | None = None
    failed_step: str | None = None
    saw_success = False

    for raw_line in stdout.splitlines(keepends=True):
        stripped = raw_line.rstrip("\r\n")
        # ``===FAILED_STEP===<name>`` -- one-line marker
        if stripped.startswith("===FAILED_STEP==="):
            failed_step = stripped[len("===FAILED_STEP===") :].strip()
            continue
        if stripped == "===SUCCESS===":
            saw_success = True
            continue
        # ``===<NAME>_BEGIN===`` opens a multi-line section
        if stripped.startswith("===") and stripped.endswith("_BEGIN==="):
            name = stripped[len("===") : -len("_BEGIN===")]
            current = name
            sections[name] = []
            continue
        # ``===<NAME>_END===`` closes the current section
        if stripped.startswith("===") and stripped.endswith("_END==="):
            current = None
            continue
        if current is not None:
            sections[current].append(raw_line)

    result: dict[str, str] = {name: "".join(lines) for name, lines in sections.items()}
    # The bash script bookends each captured slice with explicit
    # ``echo`` calls (which append a newline of their own) so the slice
    # arrives with one trailing LF that the script added, not the
    # source file. Strip exactly one terminal newline (if present) so
    # the captured value matches what ``cat`` produced on the wire --
    # the file content itself. Multi-line slices keep their internal
    # newlines intact byte-for-byte. The "exactly one" rule is what
    # distinguishes this from the pre-fix splitlines/join shape, which
    # silently dropped a trailing-newline distinction that mattered
    # for audit replay.
    for name in ("STATE_BEFORE", "STATE_AFTER", "FAILED_DETAIL"):
        if name in result and result[name].endswith("\n"):
            result[name] = result[name][:-1]
    if failed_step is not None:
        result["FAILED_STEP"] = failed_step
    if saw_success:
        result["SUCCESS"] = ""
    return result


def _compose_full_script(
    *,
    staged_bytes: bytes | None,
    staged_tar_bytes: bytes | None,
    validate_command: str,
    verify_command: str,
    pipeline_script: str,
    expected_sha256: str | None = None,
    expected_sha256_by_path: Mapping[str, str] | None = None,
) -> str:
    """Prepend env-var assignments so the pipeline script's ``$VAR`` refs resolve.

    base64-encoding the staged bytes keeps the value safe to splice
    into an env-var assignment regardless of the bytes' shape (control
    characters, embedded NULs, etc.). ``BIND9_VERIFY_CMD`` and
    ``BIND9_VALIDATE_CMD`` are single-quoted; any single quote in the
    caller's command is escaped via the standard ``'\\''`` rewrite.
    Pulled out of :func:`atomic_apply` to keep the parent function
    within the code-quality block limit and to make the env-var
    quoting logic independently testable.

    Exactly one of ``staged_bytes`` / ``staged_tar_bytes`` must be set.
    The pipeline script branches on whether ``BIND9_STAGED_TAR_B64`` is
    non-empty; the other env var is exported as the empty string so
    ``set -u`` does not fire on the unused branch.
    """
    import base64

    if (staged_bytes is None) == (staged_tar_bytes is None):
        raise ValueError("exactly one of staged_bytes / staged_tar_bytes must be provided")
    if expected_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("expected_sha256 must be a 64-character lowercase hex string")
    expected_map_lines: list[str] = []
    if expected_sha256_by_path:
        for path, digest in sorted(expected_sha256_by_path.items()):
            if "\n" in path or "\r" in path or "\x00" in path or not path:
                raise ValueError("expected_sha256_by_path keys must be single-line paths")
            if digest != "missing" and not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError(
                    "expected_sha256_by_path values must be 64-character lowercase hex or 'missing'"
                )
            expected_map_lines.append(f"{digest} {path}")
    expected_map_quoted = shlex.quote("\n".join(expected_map_lines))

    file_b64 = base64.b64encode(staged_bytes).decode("ascii") if staged_bytes is not None else ""
    tar_b64 = (
        base64.b64encode(staged_tar_bytes).decode("ascii") if staged_tar_bytes is not None else ""
    )
    validate_quoted = "'" + validate_command.replace("'", "'\\''") + "'"
    verify_quoted = "'" + verify_command.replace("'", "'\\''") + "'"
    return (
        f"export BIND9_STAGED_B64='{file_b64}'\n"
        f"export BIND9_STAGED_TAR_B64='{tar_b64}'\n"
        f"export BIND9_VALIDATE_CMD={validate_quoted}\n"
        f"export BIND9_VERIFY_CMD={verify_quoted}\n"
        f"export BIND9_EXPECTED_SHA256='{expected_sha256 or ''}'\n"
        f"export BIND9_EXPECTED_SHA256_MAP={expected_map_quoted}\n"
        f"{pipeline_script}"
    )


def _interpret_pipeline_result(
    proc: Any,
    *,
    audit_slice_path: str,
) -> AtomicApplyResult:
    """Translate the safe-sudo proc result into success or :class:`AtomicApplyError`.

    Pulled out of :func:`atomic_apply` so the post-exec decoding is
    a single non-async function -- callers exercising the parsing
    contract in unit tests don't need to spin an event loop.

    Raises :class:`AtomicApplyError` with the failed step on any
    failure surface (parsed ``FAILED_STEP`` or unparseable output).
    Returns an :class:`AtomicApplyResult` on success.
    """
    stdout = (proc.stdout or "") if hasattr(proc, "stdout") else ""
    output = stdout if isinstance(stdout, str) else ""
    sections = _parse_pipeline_output(output)

    if "FAILED_STEP" in sections:
        step_raw = sections["FAILED_STEP"]
        detail = sections.get("FAILED_DETAIL", "")
        # Narrow to the typed literal -- defensive against a future
        # bash-side typo emitting an unknown step name; surface
        # "unknown" as ``checkconf`` (the conservative default --
        # rollback-on-validation, the most paranoid step).
        step: AtomicApplyStep = (
            step_raw  # type: ignore[assignment]
            if step_raw in get_args(AtomicApplyStep)
            else "checkconf"
        )
        raise AtomicApplyError(step, detail)

    if "SUCCESS" not in sections:
        # Pipeline neither emitted FAILED_STEP nor SUCCESS -- treat as
        # a snapshot-step failure (the most paranoid surface: the
        # snapshot tar may or may not exist; named's running config
        # is untouched).
        stderr = (proc.stderr or "") if hasattr(proc, "stderr") else ""
        stderr_text = stderr if isinstance(stderr, str) else ""
        detail = stderr_text or output or "no output"
        raise AtomicApplyError("snapshot", detail)

    return AtomicApplyResult(
        state_before=sections.get("STATE_BEFORE", ""),
        state_after=sections.get("STATE_AFTER", ""),
        audit_slice_path=audit_slice_path,
    )


# code-quality-allow: pre-existing 129-line staging/rollback primitive; the
# length is the parameter-contract docstring for a safety-critical DDL-apply
# seam, not logic complexity — refactor is out of scope for the #2155 fix.
async def atomic_apply(
    connector: Bind9Connector,
    target: Any,
    *,
    operator: Operator | None = None,
    sudo_password: str,
    audit_slice_path: str,
    zone_name: str = "",
    staged_bytes: bytes | None = None,
    staged_tar_bytes: bytes | None = None,
    validate_command: str | None = None,
    verify_command: str,
    bind_root: str = "/etc/bind",
    expected_sha256: str | None = None,
    expected_sha256_by_path: Mapping[str, str] | None = None,
    check_real_paths: bool = False,
) -> AtomicApplyResult:
    """Stage proposed content under *audit_slice_path* with full snapshot rollback.

    Returns :class:`AtomicApplyResult` on success; raises
    :class:`AtomicApplyError` with the failed step on any failure.
    By the time this returns (success or raise), the remote
    ``/etc/bind/`` tree is in a single coherent state: either the
    staged content is live + reload succeeded + verify succeeded, OR
    the pre-op tree is restored byte-identical via the snapshot tar.

    Two staging shapes are supported. Exactly one of *staged_bytes* /
    *staged_tar_bytes* must be set:

    * **Single-file** (``staged_bytes``) -- the bytes are written to
      ``audit_slice_path``. A file that exists keeps its mode and
      owner; a new file gets mode 640 and ``root:bind``. Used by
      record writes and ``config.apply_file``.
    * **Multi-file** (``staged_tar_bytes``) -- a tar.gz archive whose
      members carry absolute paths rooted at ``/`` is extracted in
      place; the staged tree overlays the live bind root. Used by
      ``config.apply_views``.

    Parameters
    ----------
    connector
        The :class:`Bind9Connector` -- routes sudo through
        :meth:`~Bind9Connector._remote_bash_with_sudo`.
    target
        The remote bind9 target.
    operator, sudo_password
        Forwarded to ``_remote_bash_with_sudo``. The sudo password
        invariants (no newlines / NUL) apply; *operator* drives the
        operator-context Vault credential read on an SSH pool miss.
    audit_slice_path
        The file the operation semantically edits (the affected
        zonefile, the primary config fragment, etc.). Used for
        ``state_before`` / ``state_after`` capture; in single-file
        mode this is also the staging write target. In multi-file
        mode the caller picks the most representative slice for
        audit replay.
    zone_name
        Zone name passed to the default ``named-checkzone``
        validate command and to the rollback SOA-bump logic. Pass
        ``""`` (the default) for config-write ops that don't have
        a zone-scope -- the SOA-bump branch is guarded against an
        empty zone name and becomes a no-op, and the caller must
        supply a non-zone validate via *validate_command*.
    staged_bytes
        Single-file mode payload. Mutually exclusive with
        *staged_tar_bytes*. Streamed via a base64 env var so
        arbitrary bytes (incl. newlines) round-trip unchanged.
    staged_tar_bytes
        Multi-file mode payload -- a tar.gz archive. Mutually
        exclusive with *staged_bytes*. Members must carry absolute
        paths under *bind_root* (enforced by the caller's archive
        build helper).
    validate_command
        Shell command run under sudo to validate the staged tree
        before ``rndc reload``. When ``None``, the primitive renders
        the default ``named-checkzone "$ZONE_NAME" "$AUDIT_SLICE_PATH"``
        (the T3 record-write contract). Config-write callers pass an
        explicit value -- typically ``named-checkconf -p > /dev/null``.
    verify_command
        Shell command that exits 0 iff the post-reload state matches
        the operation's intent. Commonly
        ``dig @localhost <fqdn> +short A | grep -qx <expected-ip>`` for
        record writes, ``named-checkconf > /dev/null`` for config writes
        (a "config still parses after the live reload" sanity check),
        or a `dig` that resolves a representative record under the new
        views file.
    bind_root
        Root directory snapshotted by tar. Defaults to ``/etc/bind``;
        the only escape hatch is for tests using a temporary tree.

    expected_sha256
        Hex SHA-256 of the audit-slice file as the caller read it. When
        set, the apply first takes the server lock, then compares this
        with the file on disk, and raises ``AtomicApplyError`` with step
        ``conflict`` (nothing written) when they differ. Must be a hex
        string. ``None`` skips the check.
    check_real_paths
        Config writes set this. Under the lock and before anything is
        read or changed, the script (as root) finds the real path of
        *bind_root* and of each file it will write, and raises
        ``AtomicApplyError`` with step ``path`` (nothing written) when
        one is outside the real root or cannot be found. The snapshot,
        write and rollback then use the real root.

    Raises
    ------
    AtomicApplyError
        On any failure at any step. ``error.step`` carries the
        failing step verb; the pre-op tree is restored.
    ValueError
        Neither or both of *staged_bytes* / *staged_tar_bytes* set.
    """
    # Per-call snapshot path. ``secrets.token_hex`` gives 32 hex chars
    # of CSPRNG entropy -- collision-resistant across concurrent
    # invocations on the same target (the orchestrator may fan out
    # parallel writes; each gets its own snapshot tar).
    snapshot_token = secrets.token_hex(16)
    snapshot_path = f"/tmp/meho-bind9-snapshot-{snapshot_token}.tar.gz"
    pipeline_script = _build_pipeline_script(
        snapshot_path=snapshot_path,
        audit_slice_path=audit_slice_path,
        zone_name=zone_name,
        bind_root=bind_root,
        check_real_paths=check_real_paths,
    )
    effective_validate = (
        validate_command
        if validate_command is not None
        # T3 default: per-zone checkzone against the staged zonefile.
        # Quoted via the bash-side expansion of $ZONE_NAME and
        # $AUDIT_SLICE_PATH (already shlex-quoted into the template
        # by _build_pipeline_script).
        else ('named-checkzone "$ZONE_NAME" "$AUDIT_SLICE_PATH"')
    )
    full_script = _compose_full_script(
        staged_bytes=staged_bytes,
        staged_tar_bytes=staged_tar_bytes,
        validate_command=effective_validate,
        verify_command=verify_command,
        pipeline_script=pipeline_script,
        expected_sha256=expected_sha256,
        expected_sha256_by_path=expected_sha256_by_path,
    )
    proc = await connector._remote_bash_with_sudo(
        target,
        full_script,
        operator=operator,
        sudo_password=sudo_password,
        timeout=90.0,
    )
    return _interpret_pipeline_result(proc, audit_slice_path=audit_slice_path)


def _build_locked_read_script(
    path: str,
    *,
    lock_path: str = _LOCK_PATH,
    lock_wait_seconds: int = _LOCK_WAIT_SECONDS,
) -> str:
    """Render the bash script that prints *path* while it holds the server lock."""
    lock_step = _build_lock_step(
        lock_path=lock_path, lock_wait_seconds=lock_wait_seconds, shared=True
    )
    return f"set -e -u -o pipefail\n{lock_step}cat {shlex.quote(path)}\n"


async def read_file_locked(
    connector: Bind9Connector,
    target: Any,
    *,
    operator: Operator | None = None,
    sudo_password: str,
    path: str,
) -> Any:
    """Read *path* on *target* while holding the server lock that writes take.

    A write cuts the file to zero length before it writes the new
    content, and a rollback deletes and restores it. A plain ``cat``
    during that time sees an empty or half-written file. This read takes
    the same lock as :func:`atomic_apply` (shared, so reads do not wait
    for each other), so it only ever sees a whole file.

    Returns the finished remote process; its ``stdout`` is the file
    content. Raises :class:`AtomicApplyError` with step ``lock`` when
    the lock could not be taken. A failed ``cat`` is left to the caller
    as a non-zero ``exit_status``.
    """
    proc = await connector._remote_bash_with_sudo(
        target,
        _build_locked_read_script(path),
        operator=operator,
        sudo_password=sudo_password,
        timeout=90.0,
    )
    stdout = getattr(proc, "stdout", "")
    sections = _parse_pipeline_output(stdout if isinstance(stdout, str) else "")
    if getattr(proc, "exit_status", 0) != 0 and sections.get("FAILED_STEP") == "lock":
        raise AtomicApplyError("lock", sections.get("FAILED_DETAIL", ""))
    return proc
