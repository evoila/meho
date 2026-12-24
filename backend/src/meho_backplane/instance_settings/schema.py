# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``meho-settings.yaml`` file: its models, its parser and its checks.

The file is a Kubernetes-style frame (``apiVersion`` / ``kind`` /
``metadata`` / ``spec``) whose ``spec`` holds only what MEHO's database
holds: per tenant, the policies, the conventions and the targets. See
``docs/codebase/settings.md`` for the full shape and the list of what is
never in the file.

Every check here turns a problem into **one plain sentence that names the
path** (``spec.tenants[0].targets[3].host``) and never repeats the refused
value: the models set ``hide_input_in_errors=True`` and
:func:`format_validation_errors` builds sentences from the error location and
type only. :func:`parse_settings_file` runs every check and returns all the
mistakes together, so one preview lists everything that needs fixing.

Key semantics, shared by the parser and the service:

* An **absent** key leaves the stored value unchanged; an absent section
  (``policies`` / ``conventions`` / ``targets``) leaves the whole section
  unchanged.
* ``null`` in a policy means "use the instance default". Target and
  convention fields whose column cannot be empty do not accept ``null``.
* Nothing is ever deleted: an item that exists in MEHO but not in the file is
  reported as "not in file" and left alone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Final, Literal
from uuid import UUID

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
)

from meho_backplane.broadcast.events import is_secret_param_name
from meho_backplane.connectors.mail.allowlist import parse_recipient_allowlist
from meho_backplane.conventions.schemas import ConventionKind
from meho_backplane.redaction.secret_shapes import secret_shape
from meho_backplane.targets.schemas import AuthModel

__all__ = [
    "API_VERSION",
    "KIND",
    "MAX_FILE_BYTES",
    "MAX_STRING_CHARS",
    "ParsedSettings",
    "SettingsConvention",
    "SettingsFile",
    "SettingsTarget",
    "SettingsTenant",
    "TenantPolicies",
    "find_over_long_strings",
    "find_secret_shaped_values",
    "format_validation_errors",
    "parse_settings_file",
    "render_path",
]

#: The one file format this release reads and writes.
API_VERSION: Final[str] = "meho.evoila.com/v1"
KIND: Final[str] = "Settings"

#: Refuse anything larger before parsing it. A settings file for a large
#: site (hundreds of targets, dozens of conventions) is well under 1 MiB.
MAX_FILE_BYTES: Final[int] = 4 * 1024 * 1024

#: The longest text the file holds in one place: a convention body. A longer
#: string or key is refused before the secret check reads it.
MAX_STRING_CHARS: Final[int] = 64_000


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class _Strict(BaseModel):
    """Base for every file model: unknown keys are mistakes, values never echo."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class FlightRecorderPolicy(_Strict):
    """``policies.flight_recorder``: the three per-tenant capture columns."""

    enabled: StrictBool | None = None
    retention_days: Annotated[StrictInt, Field(ge=1, le=365)] | None = None
    agent_readable: StrictBool | None = None


class TenantPolicies(_Strict):
    """``spec.tenants[].policies``; ``null`` anywhere means the instance default."""

    announce_gate_enabled: StrictBool | None = None
    flight_recorder: FlightRecorderPolicy | None = None
    mail_recipient_allowlist: str | None = None
    run_approval_target_kinds: StrictBool | None = None
    knowledge_wiki_collection: Annotated[str, Field(max_length=128)] | None = None

    @field_validator("knowledge_wiki_collection")
    @classmethod
    def _blank_wiki_collection_is_none(cls, value: str | None) -> str | None:
        # An empty value means "no wiki": lessons live in MEHO only (#5976).
        if value is None or not value.strip():
            return None
        return value.strip()

    @field_validator("mail_recipient_allowlist")
    @classmethod
    def _validate_allowlist_grammar(cls, value: str | None) -> str | None:
        # Same grammar as ``PATCH /api/v1/tenants/mail-recipient-policy``.
        if value is None or value == "":
            return value
        try:
            parse_recipient_allowlist(value)
        except ValueError:
            raise ValueError(
                "is not a valid recipient allowlist (comma-separated addresses "
                "or @domains, no spaces)"
            ) from None
        return value


class SettingsConvention(_Strict):
    """``spec.tenants[].conventions[]``: one tenant convention, keyed by ``slug``.

    ``title`` and ``kind`` are needed only when the convention is new; the
    service reports their absence then. ``kind`` cannot change on import (the
    convention routes cannot change it either).
    """

    slug: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9-]*$")
    title: str = Field(default="", min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=MAX_STRING_CHARS)
    kind: ConventionKind = ConventionKind.REFERENCE
    priority: StrictInt = Field(default=0, ge=-32768, le=32767)


class SettingsTarget(_Strict):
    """``spec.tenants[].targets[]``: the ``TargetCreate`` keys, keyed by ``name``.

    The same entry shape as ``meho targets export`` (#4048). ``secret_ref`` is
    a path, never a password; absent means "MEHO works it out from the name"
    for a new target and "unchanged" for an existing one. Defaults below only
    apply to a new target.
    """

    name: str = Field(min_length=1, max_length=200)
    product: str = Field(min_length=1, max_length=100)
    version: str | None = Field(default=None, max_length=100)
    host: str = Field(min_length=1, max_length=512)
    port: Annotated[StrictInt, Field(ge=1, le=65535)] | None = None
    fqdn: str | None = None
    aliases: list[str] = Field(default_factory=list)
    auth_model: AuthModel = AuthModel.SHARED_SERVICE_ACCOUNT
    secret_ref: str | None = None
    #: ``{connector_field: source_field}`` (#3711): field names, never values.
    #: The file holds the whole map: an import removes stored entries it leaves out.
    secret_field_map: dict[str, str] = Field(default_factory=dict)
    #: Path of the read-only login of the hourly topology refresh (#7447).
    background_secret_ref: str | None = None
    verify_tls: StrictBool = True
    tls_ca_pin: str | None = None
    tls_server_name: str | None = Field(default=None, max_length=512)
    vpn_required: StrictBool = False
    preferred_impl_id: str | None = Field(default=None, max_length=200)
    flight_recorder_capture: StrictBool | None = None
    notes: str | None = None
    extras: dict[str, Any] = Field(default_factory=dict)


class SettingsTenant(_Strict):
    """``spec.tenants[]``. ``id`` is the tenant's Keycloak id (a UUID).

    ``id`` may be left out only in a one-tenant file; the tenant is then the
    importing operator's own.
    """

    id: UUID | None = None
    policies: TenantPolicies | None = None
    conventions: list[SettingsConvention] | None = None
    targets: list[SettingsTarget] | None = None


class SettingsSpec(_Strict):
    tenants: list[SettingsTenant]


class ExportedFrom(_Strict):
    mehoVersion: str | None = None  # noqa: N815 -- file key spelling
    migrationHead: str | None = None  # noqa: N815 -- file key spelling


class SettingsMetadata(_Strict):
    """Written by export, ignored by import except for the version warning."""

    exportedAt: datetime | str | None = None  # noqa: N815 -- file key spelling
    exportedFrom: ExportedFrom | None = None  # noqa: N815 -- file key spelling


class SettingsFile(_Strict):
    """The whole file. ``apiVersion`` is checked separately for a clear sentence."""

    apiVersion: str  # noqa: N815 -- file key spelling
    kind: Literal["Settings"]
    metadata: SettingsMetadata | None = None
    spec: SettingsSpec


# ---------------------------------------------------------------------------
# Paths and sentences
# ---------------------------------------------------------------------------


def render_path(loc: tuple[int | str, ...] | list[int | str]) -> str:
    """Render a location tuple as ``spec.tenants[0].targets[3].host``.

    A key name that itself looks like a secret is shown as ``<redacted>``, so a
    sentence about it never repeats it. A key name longer than
    :data:`MAX_STRING_CHARS` is shown as ``<long key>`` and never checked.
    """
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
            continue
        text = str(part)
        if len(text) > MAX_STRING_CHARS:
            name = "<long key>"
        else:
            name = "<redacted>" if _secret_kind(text) else text
        out += f".{name}" if out else name
    return out or "(file)"


#: Error types whose pydantic message is good enough after the path.
_TYPE_SENTENCES: Final[dict[str, str]] = {
    "missing": "is required",
    "extra_forbidden": "is not a known key",
    "string_type": "must be text",
    "bool_type": "must be true or false",
    "int_type": "must be a whole number",
    "list_type": "must be a list",
    "dict_type": "must be a mapping of named keys",
    "model_type": "must be a mapping of named keys",
    "model_attributes_type": "must be a mapping of named keys",
    "uuid_type": "must be a UUID",
    "uuid_parsing": "must be a UUID",
    "string_too_short": "must not be empty",
    "literal_error": "must be Settings",
    "none_required": "must be empty",
}


def _sentence_for(err: Any, prefix: tuple[int | str, ...]) -> str:
    loc = prefix + tuple(err["loc"])
    path = render_path(loc)
    etype = err["type"]
    if etype in _TYPE_SENTENCES:
        text = _TYPE_SENTENCES[etype]
    elif etype == "value_error":
        # Our own validators raise "is not ..." phrases; foreign ones
        # (TargetCreate's SSRF guard, CA-pin parser) a full message.
        text = str(err.get("ctx", {}).get("error", err["msg"]))
    else:
        text = err["msg"][:1].lower() + err["msg"][1:]
    text = text.rstrip(".")
    return f"`{path}` {text}." if text.startswith(("is ", "must ")) else f"`{path}`: {text}."


def format_validation_errors(
    exc: ValidationError,
    prefix: tuple[int | str, ...] = (),
) -> list[str]:
    """Turn a pydantic :class:`ValidationError` into one sentence per problem.

    Uses only the location and the error type / message; never the input, so a
    refused value is not shown back. ``prefix`` is prepended to every location
    (used when a nested model is validated on its own).
    """
    sentences: list[str] = []
    for err in exc.errors(include_input=False, include_url=False):
        sentence = _sentence_for(err, prefix)
        if sentence not in sentences:
            sentences.append(sentence)
    return sentences


# ---------------------------------------------------------------------------
# YAML parsing with repeated-key detection
# ---------------------------------------------------------------------------


#: What PyYAML's constructors raise for a value they cannot build: ``KeyError``
#: (``!!bool maybe``), ``AttributeError`` (``!!timestamp abc``), ``ValueError``
#: (``!!int abc``), and the rest for the same kind of fault.
_BUILD_ERRORS: Final[tuple[type[Exception], ...]] = (
    ArithmeticError,
    AttributeError,
    LookupError,
    TypeError,
    ValueError,
)


def unbuilt_value_mistake(line: int, yaml_type: str | None) -> str:
    """The sentence for a value YAML cannot build; it never repeats the value.

    *yaml_type* is the tag the file wrote on the value, ``None`` without one.
    """
    if yaml_type is None:
        return f"Line {line}: the value cannot be read; fix the value or put it in quotes."
    return (
        f"Line {line}: the value cannot be read as `!!{yaml_type}`; fix the value or drop the tag."
    )


class _DuplicateKeyLoader(yaml.SafeLoader):  # type: ignore[misc]  # yaml has no stubs here
    """``SafeLoader`` that records repeated mapping keys instead of dropping them.

    Plain ``yaml.safe_load`` keeps the last of two equal keys without a word,
    so a file with two ``host:`` lines would import whichever came second.
    """

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self.duplicates: list[tuple[str, int]] = []
        self.unreadable: list[int] = []
        self.refused: list[tuple[int, str]] = []
        self.unbuilt: list[tuple[int, str | None]] = []
        self.tagged: set[yaml.Node] = set()

    def construct_object(self, node: yaml.Node, deep: bool = False) -> Any:
        # A value PyYAML cannot build (``!!bool maybe``, ``!!int abc``, an
        # untagged ``0b_``) raises a plain Python error from inside the
        # library; a known tag on the wrong kind of value (``!!bool [true]``)
        # raises a ConstructorError for that node. Record the line, and the
        # tag when the file wrote one, and build nothing; the caller refuses
        # the file.
        old_deep: bool = self.deep_construct  # type: ignore[has-type]  # yaml has no stubs here
        try:
            return super().construct_object(node, deep=deep)
        except _BUILD_ERRORS:
            pass
        except yaml.constructor.ConstructorError as exc:
            # Only the innermost node the error came from, only a known tag
            # the file wrote, and only when the error is at that node's own
            # start (its kind is wrong, not a child inside it); anything else
            # stays a YAML syntax mistake.
            if not hasattr(exc, "meho_node"):
                exc.meho_node = node
            at_node = getattr(exc.problem_mark, "index", None) == node.start_mark.index
            if exc.meho_node is not node or not at_node or not self._known_tag_written(node):
                raise
        self.recursive_objects.pop(node, None)
        self.deep_construct = old_deep
        written = node.tag.rsplit(":", 1)[-1] if node in self.tagged else None
        self.unbuilt.append((node.start_mark.line + 1, written))
        return None

    def _known_tag_written(self, node: yaml.Node) -> bool:
        return node in self.tagged and node.tag in self.yaml_constructors

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node:
        # Refuse anchors (``&name``) and aliases (``*name``) before any node is
        # built: each alias would count as a full copy in every later walk.
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
            raise _AnchorRefusedError(problem_mark=event.start_mark)
        node: yaml.Node = super().compose_node(parent, index)
        if getattr(event, "tag", None) not in (None, "!"):
            self.tagged.add(node)
        return node


class _AnchorRefusedError(yaml.composer.ComposerError):  # type: ignore[misc]  # yaml has no stubs here
    """A YAML anchor or alias: the settings file writes every value out."""


def _construct_mapping_checked(loader: _DuplicateKeyLoader, node: yaml.MappingNode) -> Any:
    loader.flatten_mapping(node)
    seen: set[Any] = set()
    for key_node, _value_node in node.value:
        unbuilt_before = len(loader.unbuilt)
        key = loader.construct_object(key_node, deep=True)
        if len(loader.unbuilt) > unbuilt_before:
            continue  # a key YAML cannot build is its own mistake, never a repeat
        try:
            repeated = key in seen
            seen.add(key)
        except TypeError:
            continue  # unhashable key: construct_mapping raises the real error
        if repeated:
            loader.duplicates.append((str(key), key_node.start_mark.line + 1))
    return loader.construct_mapping(node, deep=True)


def _construct_timestamp_checked(loader: _DuplicateKeyLoader, node: yaml.ScalarNode) -> Any:
    # A date-shaped value that is no real date (``2026-99-99``) makes PyYAML
    # raise ValueError; record the line and keep the text instead.
    try:
        return loader.construct_yaml_timestamp(node)
    except (ValueError, OverflowError):
        loader.unreadable.append(node.start_mark.line + 1)
        return loader.construct_scalar(node)


#: YAML types no setting uses, each of which would hide its contents from the
#: secret check: ``binary`` holds encoded bytes (a base64 JWT comes out as text
#: later), ``pairs`` and ``omap`` build tuples and ``set`` builds a set, which
#: then reach JSON as plain lists.
_REFUSED_YAML_TYPES: Final[tuple[str, ...]] = ("binary", "omap", "pairs", "set")


def _construct_refused(loader: _DuplicateKeyLoader, node: yaml.Node) -> None:
    # Record the line and build nothing, so the value is never decoded.
    loader.refused.append((node.start_mark.line + 1, node.tag.rsplit(":", 1)[-1]))


for _yaml_type in _REFUSED_YAML_TYPES:
    _DuplicateKeyLoader.add_constructor(f"tag:yaml.org,2002:{_yaml_type}", _construct_refused)
_DuplicateKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_checked,
)
_DuplicateKeyLoader.add_constructor("tag:yaml.org,2002:timestamp", _construct_timestamp_checked)


# ---------------------------------------------------------------------------
# Secret-shaped values
# ---------------------------------------------------------------------------

#: A mask is never "keep the stored value"; it is refused like any other secret.
_MASK_RE: Final = re.compile(
    r"^(\*+|<\s*(keep|redacted|masked|secret|unchanged|hidden)\s*>)$", re.I
)


def _secret_kind(text: str) -> str | None:
    """Name what *text* looks like ("a private key", "a JWT", ...) or ``None``.

    The secret shapes are the one list of the redaction package
    (:func:`~meho_backplane.redaction.secret_shapes.secret_shape`); the
    approval card and the stored result hide the same shapes.
    """
    if _MASK_RE.match(text.strip()):
        return "a mask"
    return secret_shape(text)


def contains_secret(text: str) -> bool:
    """Whether *text*, or any word in it, looks like a secret (used to scrub messages)."""
    return bool(_secret_kind(text)) or any(
        _secret_kind(word) for word in re.split(r"[\s'\"`,;()]+", text) if word
    )


def find_secret_shaped_values(data: Any, loc: tuple[int | str, ...] = ()) -> list[str]:
    """Walk *data* and return one sentence per string that looks like a secret.

    Checks every string value and every mapping key against the secret
    shapes of :func:`~meho_backplane.redaction.secret_shapes.secret_shape`
    (a private key, a JWT, a vendor access token, a password in a link, ...,
    also after one base64 decode) and refuses masks such as ``*`` or
    ``<keep>``. A ``CERTIFICATE`` block passes, so ``tls_ca_pin`` works. Under ``extras``, a
    key named like a credential (``password``, ``api_key``, ...) is refused
    whatever its value, since an ordinary password has no shape to find; the
    name rule is :func:`~meho_backplane.broadcast.events.is_secret_param_name`,
    the one the broadcast scrub and the approval echo use. The
    sentence names the path only, never the value.
    """
    sentences: list[str] = []
    if isinstance(data, dict):
        under_extras = "extras" in loc
        for key, value in data.items():
            child = (*loc, str(key))
            if isinstance(key, str) and (kind := _secret_kind(key)):
                sentences.append(_secret_sentence(child, kind, is_key=True))
            elif under_extras and isinstance(key, str) and is_secret_param_name(key):
                sentences.append(
                    f"`{render_path(child)}` is named like a credential; the settings file "
                    f"never carries secrets, so store it in OpenBao and refer to it with "
                    f"`secret_ref`."
                )
                continue
            sentences.extend(find_secret_shaped_values(value, child))
    elif isinstance(data, list | tuple | set | frozenset):
        for index, item in enumerate(data):
            sentences.extend(find_secret_shaped_values(item, (*loc, index)))
    elif isinstance(data, str) and (kind := _secret_kind(data)):
        sentences.append(_secret_sentence(loc, kind, is_key=False))
    return sentences


def find_over_long_strings(data: Any, loc: tuple[int | str, ...] = ()) -> list[str]:
    """Walk *data* and return one sentence per string or key over the limit.

    The limit is :data:`MAX_STRING_CHARS`. A long key is named by the path of
    its mapping, never by itself, and its value is not walked.
    """
    sentences: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(key, str) and len(key) > MAX_STRING_CHARS:
                sentences.append(
                    f"`{render_path(loc)}` has a key name longer than "
                    f"{MAX_STRING_CHARS:,} characters; the settings file holds no text "
                    f"that long."
                )
                continue
            sentences.extend(find_over_long_strings(value, (*loc, str(key))))
    elif isinstance(data, list | tuple | set | frozenset):
        for index, item in enumerate(data):
            sentences.extend(find_over_long_strings(item, (*loc, index)))
    elif isinstance(data, str) and len(data) > MAX_STRING_CHARS:
        sentences.append(
            f"`{render_path(loc)}` is longer than {MAX_STRING_CHARS:,} characters; "
            f"the settings file holds no text that long."
        )
    return sentences


def _secret_sentence(loc: tuple[int | str, ...], kind: str, *, is_key: bool) -> str:
    what = "key name" if is_key else "value"
    if kind == "a mask":
        return (
            f"`{render_path(loc)}` holds a mask; a mask never means "
            f'"keep the stored value", so write the real setting or leave the key out.'
        )
    return (
        f"`{render_path(loc)}` has a {what} that looks like {kind}; the settings "
        f"file never carries secrets, so store it in OpenBao and refer to it with "
        f"`secret_ref`."
    )


# ---------------------------------------------------------------------------
# Whole-file parse
# ---------------------------------------------------------------------------


@dataclass
class ParsedSettings:
    """Result of :func:`parse_settings_file`: the model (if valid) and every mistake."""

    model: SettingsFile | None
    mistakes: list[str] = field(default_factory=list)
    raw: Any = None


def _repeated_item_mistakes(model: SettingsFile) -> list[str]:
    """Two tenants with one id, or two conventions / targets with one key."""
    mistakes: list[str] = []
    seen_tenants: dict[UUID | None, int] = {}
    for ti, tenant in enumerate(model.spec.tenants):
        if tenant.id in seen_tenants:
            mistakes.append(
                f"`spec.tenants[{ti}]` repeats the tenant at "
                f"`spec.tenants[{seen_tenants[tenant.id]}]`; list each tenant once."
            )
        else:
            seen_tenants[tenant.id] = ti
        for section, attr in (("conventions", "slug"), ("targets", "name")):
            seen: dict[str, int] = {}
            for i, item in enumerate(getattr(tenant, section) or []):
                key = getattr(item, attr)
                if key in seen:
                    mistakes.append(
                        f"`spec.tenants[{ti}].{section}[{i}].{attr}` repeats "
                        f"`spec.tenants[{ti}].{section}[{seen[key]}]`; list each one once."
                    )
                else:
                    seen[key] = i
    return mistakes


def _missing_tenant_id_mistakes(model: SettingsFile) -> list[str]:
    tenants = model.spec.tenants
    if len(tenants) < 2:
        return []
    return [
        f"`spec.tenants[{ti}].id` is required when the file names more than one tenant."
        for ti, tenant in enumerate(tenants)
        if tenant.id is None
    ]


def _yaml_error_sentence(exc: yaml.MarkedYAMLError) -> str:
    # Only the line: PyYAML's problem text can quote the input (an unknown
    # tag, say), and nothing here has been checked for secrets yet.
    mark = exc.problem_mark or exc.context_mark
    where = f" on line {mark.line + 1}" if mark is not None else ""
    if isinstance(exc, _AnchorRefusedError):
        return (
            f"The file is not valid YAML{where}: anchors (`&`) and aliases (`*`) "
            "are not accepted; write each value out."
        )
    return f"The file is not valid YAML{where}."


def _load_yaml(content: bytes) -> tuple[Any, _DuplicateKeyLoader] | str:
    """Size, encoding and YAML syntax: the loaded data and its loader, or one mistake."""
    if len(content) > MAX_FILE_BYTES:
        return f"The file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MiB."
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return "The file is not UTF-8 text."

    try:
        loader = _DuplicateKeyLoader(text)
    except yaml.YAMLError:
        # The reader refuses control characters before parsing starts.
        return "The file is not valid YAML: it holds characters YAML refuses."
    try:
        return loader.get_single_data(), loader
    except yaml.MarkedYAMLError as exc:
        return _yaml_error_sentence(exc)
    except (yaml.YAMLError, ValueError, TypeError, OverflowError, RecursionError):
        # Any other value PyYAML cannot convert; never a server error.
        return "The file is not valid YAML."
    finally:
        loader.dispose()


def parse_settings_file(content: bytes) -> ParsedSettings:
    """Parse and check *content*; collect every mistake as one sentence each.

    Order: size and encoding, YAML syntax (anchors and aliases are refused),
    repeated keys, refused YAML types, ``apiVersion``, over-long strings,
    secret-shaped values, the model, repeated items. All checks that can run do run, so a file with
    an unknown key, an unknown ``apiVersion`` and a
    target with no host yields three sentences. The exceptions are an
    over-long string and a secret: once one is found nothing else is checked
    and no model is returned, so no later check (or the import) ever handles
    the value.
    """
    loaded = _load_yaml(content)
    if isinstance(loaded, str):
        return ParsedSettings(None, [loaded])
    raw, loader = loaded

    mistakes = [
        f"Line {line}: the key `{render_path((key,))}` appears twice in the same block."
        for key, line in loader.duplicates
    ]
    mistakes.extend(
        f"Line {line}: the value looks like a date but is not a real date."
        for line in loader.unreadable
    )
    if loader.refused or loader.unbuilt:
        # Stop like a secret does: the value was never decoded or checked.
        mistakes.extend(
            f"Line {line}: `!!{yaml_type}` values are not accepted; the settings file "
            f"holds only text, numbers, true/false, lists and mappings."
            for line, yaml_type in dict.fromkeys(loader.refused)
        )
        mistakes.extend(unbuilt_value_mistake(*each) for each in dict.fromkeys(loader.unbuilt))
        return ParsedSettings(None, mistakes)
    if not isinstance(raw, dict):
        mistakes.append("The file must be a mapping with apiVersion, kind, metadata and spec.")
        return ParsedSettings(None, mistakes, raw)

    api_version = raw.get("apiVersion")
    if api_version is not None and api_version != API_VERSION:
        mistakes.append(f"`apiVersion` is not a file format this MEHO reads; use `{API_VERSION}`.")
    too_long = find_over_long_strings(raw)
    if too_long:
        # Stop like a secret does: the secret check never read these values.
        return ParsedSettings(None, [*mistakes, *too_long])
    secrets = find_secret_shaped_values(raw)
    if secrets:
        # Stop here: no later check may see, and so repeat, a refused value.
        return ParsedSettings(None, [*mistakes, *secrets])

    model: SettingsFile | None = None
    try:
        model = SettingsFile.model_validate(raw)
    except ValidationError as exc:
        mistakes.extend(format_validation_errors(exc))
    if model is not None:
        mistakes.extend(_repeated_item_mistakes(model))
        mistakes.extend(_missing_tenant_id_mistakes(model))
    if mistakes:
        return ParsedSettings(None if model is None else model, mistakes, raw)
    return ParsedSettings(model, [], raw)
