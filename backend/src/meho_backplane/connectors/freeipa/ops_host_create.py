# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Metadata of ``freeipa.host.create``: a new host with a one-time join password kept in Vault.

The call makes a password that lets a machine join the realm, so it is
``dangerous``, waits until a second person approves, and is declared
``credential_mint`` in ``op_classes.py``: no grant covers it. The body and
the approval preview live in :mod:`meho_backplane.connectors.freeipa.host_create`.
"""

from __future__ import annotations

from typing import Any, Final

from meho_backplane.connectors.freeipa._op_common import (
    APPROVAL_NOTE,
    DESCRIPTION_SCHEMA,
    GROUP_HOSTS,
    FreeipaTypedOp,
    write_op,
)
from meho_backplane.connectors.freeipa.host_create import HOST_CREATE_OP_ID

__all__ = ["HOST_CREATE_OPS", "HOST_NAME_PATTERN"]

#: A fully qualified DNS name: two or more labels of letters, digits and
#: hyphens. The name becomes part of a Vault path, so nothing else may pass.
#: ``(?![\s\S])`` ends the pattern, so a trailing line break fails too.
HOST_NAME_PATTERN: Final[str] = (
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+(?![\s\S])"
)

_RESPONSE: dict[str, Any] = {
    "host": {
        "type": "string",
        "description": "The host's fully qualified name in lower case, as FreeIPA stores it.",
    },
    "created": {
        "type": "boolean",
        "description": "True: FreeIPA added the host. A call that does not fail always added it.",
    },
    "otp_ref": {
        "type": ["string", "null"],
        "description": (
            "Where the one-time password is: <path>#otp on Vault's secret mount. Pass it as it "
            "is in secret_env of linux.script.run_as_root. null when the Vault write failed."
        ),
    },
    "vault_version": {
        "type": ["integer", "null"],
        "description": "The version of the Vault secret. null when the Vault write failed.",
    },
    "vault_error": {
        "type": "string",
        "description": "Only when the Vault write failed: the kind of Vault error.",
    },
    "next_step": {
        "type": "string",
        "description": "Only when the Vault write failed: what to do now.",
    },
}

HOST_CREATE_OPS: tuple[FreeipaTypedOp, ...] = (
    write_op(
        group_key=GROUP_HOSTS,
        op_id=HOST_CREATE_OP_ID,
        handler_attr="host_create",
        summary=(
            "Add a host to the IPA domain with a one-time join password kept in Vault. Waits "
            "until a second person approves."
        ),
        description=(
            "Runs the IPA command host_add with random. FreeIPA makes a one-time password. "
            "MEHO writes it straight to Vault and returns only where it is, never the password. "
            "A new machine then joins once with it, through linux.script.run_as_root with "
            "secret_env."
        ),
        properties={
            "host": {
                "type": "string",
                "minLength": 3,
                "maxLength": 253,
                "pattern": HOST_NAME_PATTERN,
                "description": (
                    "The new host's fully qualified name, for example web01.example.test."
                ),
            },
            "description": DESCRIPTION_SCHEMA,
            "force": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Optional, default false. true: skip FreeIPA's DNS check. Use it when the "
                    "IPA domain has no DNS service of its own and the name is not in DNS yet."
                ),
            },
        },
        required=["host"],
        example={"host": "web01.example.test", "description": "Web server of the lab"},
        response=_RESPONSE,
        tags=("host", "enrollment"),
        safety_level="dangerous",
        changes_rights=True,
        effect="change",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="mint",
        caller_address=False,
        llm_instructions={
            "when_to_call": (
                "Call to add a new machine to the IPA domain before it joins, for example a new "
                "RHEL server. FreeIPA makes a one-time password for the join. MEHO puts it in "
                "Vault, so you never see it."
            ),
            "preconditions": (
                f"{APPROVAL_NOTE} No host with this name may exist; check with "
                "freeipa.host.show. FreeIPA checks that the name is in DNS; set force to true "
                "when the IPA domain has no DNS service of its own and the name is not in DNS "
                "yet. MEHO writes to Vault with the Vault login of whoever runs the approved "
                "call, the approver or the asking agent; it needs create and update on the path."
            ),
            "output_shape": (
                "{host, created, otp_ref, vault_version}. otp_ref says where the password is; "
                "it is never the password. When the Vault write failed, otp_ref is null, "
                "vault_error names the kind of error, and next_step says what to do."
            ),
            "next_step": (
                "To join the machine: make it a linux-ssh target, then call "
                "linux.script.run_as_root (preview it first and pass its preview_hash) "
                "with the reviewed script backend/src/meho_backplane/connectors/freeipa/scripts/"
                'join-client.sh, secret_env {"IPA_OTP": <otp_ref>}, env IPA_SERVER, '
                "IPA_DOMAIN, IPA_REALM and IPA_HOSTNAME (the approver sees them), "
                "and the script's expected_sha256 (docs/cross-repo/freeipa-onboarding.md). Then "
                "check with freeipa.host.show and delete the Vault secret with vault.kv.delete. "
                "A DuplicateEntry error means the host exists already: check it with "
                "freeipa.host.show before you delete anything."
            ),
        },
    ),
)
