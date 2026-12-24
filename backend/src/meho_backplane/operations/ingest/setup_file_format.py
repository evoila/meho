# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Read a connector setup file (version 1) and say what an import did with it.

The export writes the file (:mod:`~meho_backplane.operations.ingest.setup_file`);
the format is in ``docs/codebase/connector-setup-file.md``.
:func:`parse_setup_file` checks the whole file before an import writes
anything. A file it does not read fully is refused
(:class:`SetupFileRefusedError`). The refusal names the place in the file and
never repeats a text of the file.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    ValidationError,
)

__all__ = [
    "SETUP_FILE_FORMAT",
    "SETUP_FILE_VERSION",
    "ParsedSetupFile",
    "SetupFileOutcome",
    "SetupFileRaisedOp",
    "SetupFileRefusedError",
    "SetupFileSkippedOp",
    "SetupGroup",
    "SetupOperation",
    "parse_setup_file",
]

#: The name of the format, the first key a reader checks.
SETUP_FILE_FORMAT: Final[str] = "meho-connector-setup"
#: The version of the format. A change that a reader of version 1 cannot read raises it.
SETUP_FILE_VERSION: Final[int] = 1

_Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_Method = Annotated[str, StringConstraints(pattern=r"^[A-Z]{1,16}$")]
_Path = Annotated[str, StringConstraints(min_length=1)]
_GroupKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]


class SetupFileRefusedError(ValueError):
    """The import refuses the setup file. Nothing is written.

    *code* is a stable name of the reason for the REST answer.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code

    def detail(self) -> dict[str, str]:
        """The structured body of the REST ``422``."""
        return {"detail": self.code, "message": str(self)}


class _Part(BaseModel):
    """A part of the file. A field this version does not know is refused."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class _Connector(_Part):
    connector_id: str
    product: str
    version: str
    auth_scheme: str | None


class _ApiFile(_Part):
    sha256: _Sha256


class _Confirmed(_Part):
    at: AwareDatetime
    by: Literal["person", "connector_package"]


class SetupGroup(_Part):
    """One group of the file."""

    key: _GroupKey
    name: str = Field(min_length=1, max_length=128)
    when_to_use: str = Field(min_length=1, max_length=2048)
    category: str | None
    labels: dict[str, str]
    confirmed: _Confirmed | None


class _Attributes(_Part):
    """The nine attributes; ``None`` where nobody at the source confirmed one."""

    effect: Literal["read", "change"] | None
    credential: Literal["read", "mint", "write", "use"] | None
    changes_rights: bool | None
    caller_address: bool | None
    cannot_be_undone: bool | None
    runs_caller_code: bool | None
    turns_off_safeguard: bool | None
    interrupts_service: bool | None
    deletes: bool | None


class SetupOperation(_Part):
    """One operation of the file."""

    method: _Method
    path: _Path
    parameter_schema_sha256: _Sha256
    group: _GroupKey | None
    is_enabled: bool
    custom_description: str | None
    #: Not in the file when the person who exported it may not read them.
    llm_instructions: dict[str, JsonValue] | None = None
    category: str | None
    labels: dict[str, str]
    risk_level: Literal["safe", "caution", "dangerous", "destructive"] | None
    always_needs_approval: bool
    deletes_at_import: bool | None
    attributes: _Attributes

    @property
    def name(self) -> str:
        """``METHOD path``, the way an answer names the operation."""
        return f"{self.method} {self.path}"


class _Note(_Part):
    method: _Method
    path: _Path
    note: Literal["approval_turned_off_at_source"]


class _SetupFile(_Part):
    format: Literal["meho-connector-setup"]
    format_version: Literal[1]
    connector: _Connector
    api_files: list[_ApiFile] = Field(min_length=1)
    groups: list[SetupGroup]
    operations: list[SetupOperation] = Field(min_length=1)
    notes: list[_Note]
    left_out: list[str]


@dataclass(frozen=True)
class ParsedSetupFile:
    """A checked setup file and the SHA-256 of its text."""

    content: _SetupFile
    sha256: str

    @property
    def source(self) -> str:
        """Where a proposal of this file comes from, as stored with it."""
        return f"file:{self.sha256}"

    def refuse_other_connector(self, *, product: str, version: str) -> None:
        """Refuse the file when it was made for another product or version."""
        made_for = self.content.connector
        if (made_for.product, made_for.version) != (product, version):
            raise SetupFileRefusedError(
                "setup_file_other_connector",
                "the setup file was made for another product or version than the import names. "
                "Nothing was imported.",
            )


class SetupFileSkippedOp(BaseModel):
    """One operation that got no proposal, and why."""

    model_config = ConfigDict(frozen=True)

    operation: str = Field(description="Method and path of the operation.")
    reason: str


class SetupFileRaisedOp(BaseModel):
    """One operation the setup file made stricter in the importing scope."""

    model_config = ConfigDict(frozen=True)

    op_id: str
    safety_level: str


class SetupFileOutcome(BaseModel):
    """What an import did with the setup file next to its API files."""

    model_config = ConfigDict(frozen=True)

    sha256: str = Field(description="SHA-256 of the setup file.")
    auth_scheme_at_source: str | None = Field(
        description=(
            "The sign-in type of the connector at the source. The import does not apply it: "
            "choose it with auth_scheme."
        )
    )
    groups_created: int
    proposals_stored: int = Field(
        description="Operations that got a proposal. Nobody has confirmed a proposal yet."
    )
    without_proposal: list[SetupFileSkippedOp] = Field(
        description="Operations of the import or of the setup file that got no proposal."
    )
    raised_ops: list[SetupFileRaisedOp] = Field(
        description="Operations with a stricter risk level from the setup file. It holds at once."
    )
    approval_off_not_applied: list[str] = Field(
        description=(
            "Operations whose approval was turned off at the source. MEHO never applies this."
        )
    )


def _invalid(why: str) -> SetupFileRefusedError:
    return SetupFileRefusedError(
        "setup_file_invalid", f"the setup file cannot be read: {why}. Nothing was imported."
    )


def _field_names(model: type[BaseModel]) -> frozenset[str]:
    return frozenset(model.model_fields)


#: The names a refusal may repeat: they come from the format, not from the file.
_KNOWN_NAMES: Final[frozenset[str]] = frozenset().union(
    *(
        _field_names(part)
        for part in (
            _SetupFile,
            _Connector,
            _ApiFile,
            _Confirmed,
            SetupGroup,
            _Attributes,
            SetupOperation,
            _Note,
        )
    )
)


def _place(location: tuple[int | str, ...]) -> str:
    """The place of an error, up to the first name that comes from the file itself."""
    place = ""
    for part in location:
        if isinstance(part, int):
            place += f"[{part}]"
        elif part in _KNOWN_NAMES:
            place += f".{part}" if place else part
        else:
            break
    return place or "the top of the file"


def _load(text: str) -> Any:
    """Decode the JSON and refuse what the database cannot store."""
    try:
        raw = json.loads(text)
        # NaN, Infinity and half of a surrogate pair pass the JSON decoder.
        clean = json.dumps(raw, allow_nan=False, ensure_ascii=False)
        clean.encode()
    except (ValueError, RecursionError):
        raise _invalid("it is not valid JSON") from None
    if "\\u0000" in clean.replace("\\\\", ""):
        raise _invalid("it holds a NUL character")
    return raw


def _refuse_credentials(raw: dict[str, Any]) -> None:
    # Imported here: the export reads the format's constants from this module.
    from meho_backplane.operations.ingest.setup_file import (
        InstallValueInTextError,
        refuse_credentials,
    )

    try:
        refuse_credentials(raw)
    except InstallValueInTextError as exc:
        raise _invalid(f"{exc.field or 'a field'} of {exc.where} holds {exc.kind}") from None


def parse_setup_file(text: str) -> ParsedSetupFile:
    """Read and check the *text* of a setup file.

    Raises :class:`SetupFileRefusedError` for text that is not JSON, another
    format, a version this MEHO does not read, a missing, unknown or wrong
    field, a group or an operation named twice, an operation in a group the
    file does not list, and a text that looks like a credential.
    """
    raw = _load(text)
    if not isinstance(raw, dict) or raw.get("format") != SETUP_FILE_FORMAT:
        raise _invalid("it is not a MEHO connector setup file")
    version = raw.get("format_version")
    if type(version) is not int or version != SETUP_FILE_VERSION:
        raise SetupFileRefusedError(
            "setup_file_version_unsupported",
            f"this MEHO reads setup files of format version {SETUP_FILE_VERSION} only. "
            "Nothing was imported.",
        )
    try:
        content = _SetupFile.model_validate_json(text)
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_context=False, include_input=False)[0]
        # ``type`` is pydantic's own word for the error; ``msg`` could hold file text.
        raise _invalid(f"{_place(first['loc'])} is wrong ({first['type']})") from None
    groups = Counter(group.key for group in content.groups)
    if any(count > 1 for count in groups.values()):
        raise _invalid("it lists a group twice")
    operations = Counter((op.method, op.path) for op in content.operations)
    if any(count > 1 for count in operations.values()):
        raise _invalid("it lists an operation twice")
    if any(op.group is not None and op.group not in groups for op in content.operations):
        raise _invalid("an operation is in a group the file does not list")
    _refuse_credentials(raw)
    return ParsedSetupFile(content=content, sha256=hashlib.sha256(text.encode()).hexdigest())
