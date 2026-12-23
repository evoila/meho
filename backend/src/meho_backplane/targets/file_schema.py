# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The shape of one record in a targets file, as a published JSON Schema.

The toolkit repos keep a ``targets.yaml`` file: a ``targets:`` list with one
record per system. ``meho targets import`` reads that file. This module
describes one record, so both sides work from one description. The same
schema is checked in as ``docs/schemas/target-record-v1.schema.json``.
``tests/test_targets_file_schema.py`` fails when this model changes and the
file was not made again.

The limits are the ones of the target write model
(:class:`~meho_backplane.targets.schemas.TargetCreate`): the length limits,
the name rule of :func:`~meho_backplane.targets.field_rules.check_target_name`,
the size of ``secret_field_map`` and the rule that a CA pin and
``verify_tls: false`` do not go together. The host rule
(:func:`~meho_backplane.targets.field_rules.check_target_host`) allows a
port or a path after the host, so it is not a pattern here; the schema
states it in words. A record that passes the schema can still be refused
when its host is a private or local address and no allow list permits it.

The model is for the schema file and for tests. The import does not use it:
the import maps keys itself (``cli/internal/cmd/targets/import.go``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from meho_backplane.connectors.schemas import AuthModel, ProbeFailureReason
from meho_backplane.targets.schemas import SECRET_FIELD_MAP_MAX_ENTRIES, SecretFieldName

#: The number in the schema file name.
TARGET_RECORD_SCHEMA_VERSION = "1"

#: The name rule of ``check_target_name`` as a pattern: no whitespace, no
#: control character (Unicode category Cc) and no ``/``. In a Python regex
#: ``$`` also matches before a final line break; the ``(?!\n)`` refuses that,
#: so ``"node\n"`` fails like it does in the write model.
_NAME_PATTERN = r"^[^\s/\x00-\x1f\x7f-\x9f]+$(?!\n)"

_HOST_RULE = (
    "An IPv4 address, an IPv6 address or a DNS host name (letters, digits and "
    "'-', at most 253 characters). A port or a path after the host is allowed."
)

#: A ``tls_ca_pin`` with ``verify_tls: false`` is refused by the write model.
#: A blank pin (empty or only whitespace) counts as no pin there, so the rule
#: fires only for a pin with a character that is not whitespace.
_CA_PIN_NEEDS_VERIFY_TLS: dict[str, Any] = {
    "not": {
        "required": ["tls_ca_pin", "verify_tls"],
        "properties": {
            "tls_ca_pin": {"type": "string", "pattern": r"\S"},
            "verify_tls": {"const": False},
        },
    }
}

TargetAlias = Annotated[str, StringConstraints(min_length=1, pattern=_NAME_PATTERN)]


class FingerprintRecord(BaseModel):
    """The detected product and version of a system.

    MEHO fills this in when it probes the target. A file may carry it, but
    the import skips it with a warning and never writes it. ``reason`` and
    ``refusal`` are optional: a record without them is valid, as before.
    """

    model_config = ConfigDict(extra="forbid")

    vendor: str
    product: str
    version: str | None = None
    build: str | None = None
    edition: str | None = None
    reachable: bool
    probed_at: datetime
    probe_method: str
    reason: ProbeFailureReason | None = None
    refusal: str | None = None
    extras: dict[str, Any] = Field(default_factory=dict)


class TargetRecord(BaseModel):
    """One entry of the ``targets:`` list.

    A key that is not listed here is allowed. The import keeps it in the
    target's ``extras`` and prints a warning.
    """

    # The name pattern uses a look-ahead, which the default regex engine of
    # pydantic does not support. The JSON Schema file gets the pattern as is.
    model_config = ConfigDict(
        extra="allow", regex_engine="python-re", json_schema_extra=_CA_PIN_NEEDS_VERIFY_TLS
    )

    name: str = Field(
        min_length=1,
        max_length=200,
        pattern=_NAME_PATTERN,
        description="The target's name. No spaces, line breaks, control characters or '/'.",
    )
    aliases: list[TargetAlias] = Field(
        default_factory=list,
        description="Other names of the target. The same rule as for the name.",
    )
    product: str = Field(min_length=1, max_length=100, description="The product token.")
    version: str | None = Field(
        default=None,
        max_length=100,
        description='The product version you state. Write it as text, for example "8.0".',
    )
    host: str = Field(min_length=1, max_length=512, description=_HOST_RULE)
    port: int | None = Field(default=None, ge=1, le=65535)
    fqdn: str | None = Field(default=None, description=_HOST_RULE)
    secret_ref: str | None = Field(default=None, description="A path in the credential store.")
    auth_model: AuthModel = AuthModel.SHARED_SERVICE_ACCOUNT
    vpn_required: bool = False
    verify_tls: bool = True
    tls_ca_pin: str | None = Field(
        default=None,
        description=(
            "A CA certificate bundle in PEM form. Not together with verify_tls: false. "
            "A blank value counts as no pin."
        ),
    )
    tls_server_name: str | None = Field(default=None, max_length=512)
    secret_field_map: dict[SecretFieldName, SecretFieldName] = Field(
        default_factory=dict,
        max_length=SECRET_FIELD_MAP_MAX_ENTRIES,
        description="Maps a connector field to the field name in your secret. Names only.",
    )
    background_secret_ref: str | None = Field(
        default=None,
        description=(
            "A path in the credential store: a second, read-only login that only "
            "the hourly topology refresh uses. Not the secret of secret_ref."
        ),
    )
    extras: dict[str, Any] = Field(default_factory=dict)
    notes: str | None = None
    preferred_impl_id: str | None = Field(default=None, max_length=200)
    flight_recorder_capture: bool | None = None
    fingerprint: FingerprintRecord | None = Field(
        default=None,
        description="Detected product and version. The import skips it.",
    )


def target_record_json_schema() -> dict[str, Any]:
    """The JSON Schema of one target record."""
    schema = TargetRecord.model_json_schema()
    schema["title"] = "Target record"
    schema["$id"] = (
        f"https://github.com/evoila/meho/blob/main/docs/schemas/"
        f"target-record-v{TARGET_RECORD_SCHEMA_VERSION}.schema.json"
    )
    return schema
