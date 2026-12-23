# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Read YAML text that can hold a secret, with limits and safe errors.

A kubeconfig, an RKE2 config file or a ``/wcp/login`` answer can hold a token
or a private key. :func:`load_yaml_text` reads one such text, and
:func:`safe_yaml_load` reads it like ``yaml.safe_load`` (the connector kit
exports it, with :class:`YamlTextError`):

* It refuses text larger than :data:`MAX_YAML_TEXT_BYTES`.
* It refuses anchors (``&name``) and aliases (``*name``). An alias counts as
  a full copy of the block it names, so a few nested aliases in a small text
  stand for a very large document.
* It refuses lists and maps nested deeper than :data:`MAX_YAML_DEPTH`, and a
  document with more than :data:`MAX_YAML_VALUES` values. Both are counted
  while the parser reads, before any value is built.
* Every error is a :class:`YamlTextError` whose message names at most a line
  number. PyYAML's own message quotes the bad line, and ``token: !!int abc``
  raises a ``ValueError`` that quotes ``abc``, so neither message is used and
  neither error is kept as the cause (a logged traceback would print it).
"""

from __future__ import annotations

from typing import Any

import yaml

__all__ = [
    "MAX_YAML_DEPTH",
    "MAX_YAML_TEXT_BYTES",
    "MAX_YAML_VALUES",
    "YamlTextError",
    "load_yaml_text",
    "safe_yaml_load",
]

#: The largest text :func:`load_yaml_text` reads, in UTF-8 bytes.
MAX_YAML_TEXT_BYTES = 1024 * 1024
#: The deepest nesting of lists and maps.
MAX_YAML_DEPTH = 64
#: The most values (scalars, lists and maps) in one document.
MAX_YAML_VALUES = 100_000


class YamlTextError(ValueError):
    """The text cannot be read as YAML. The message never quotes the text."""


class _AliasRefused(yaml.YAMLError):  # type: ignore[misc]  # yaml has no stubs here
    def __init__(self, line: int) -> None:
        super().__init__("anchor or alias")
        self.line = line


class _LimitRefused(yaml.YAMLError):  # type: ignore[misc]  # yaml has no stubs here
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _NoAliasLoader(yaml.SafeLoader):  # type: ignore[misc]  # yaml has no stubs here
    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._depth = 0
        self._values = 0

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node:
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
            raise _AliasRefused(event.start_mark.line + 1)
        self._values += 1
        if self._values > MAX_YAML_VALUES:
            raise _LimitRefused(f"holds more than {MAX_YAML_VALUES} values")
        if self._depth >= MAX_YAML_DEPTH:
            raise _LimitRefused(f"nests lists and maps deeper than {MAX_YAML_DEPTH} levels")
        self._depth += 1
        try:
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1


def _error_line(exc: BaseException) -> str:
    """Return `` (line N)`` for a YAML parse error, or an empty string."""
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    line = getattr(mark, "line", None)
    return f" (line {line + 1})" if isinstance(line, int) else ""


def _load_one_document(text: str) -> tuple[bool, Any]:
    loader = _NoAliasLoader(text)
    try:
        node = loader.get_single_node()
        if node is None:
            return False, None
        return True, loader.construct_document(node)
    finally:
        loader.dispose()


def load_yaml_text(text: str) -> tuple[bool, Any]:
    """Parse one YAML document of *text* with the safe loader.

    Returns ``(False, None)`` when the text holds no document (empty, or only
    comments), else ``(True, value)``.

    Raises:
        YamlTextError: The text is too large, holds an anchor or alias, nests
            too deep, holds too many values, is not valid YAML, or holds a
            value YAML cannot convert.
    """
    if len(text) > MAX_YAML_TEXT_BYTES or (
        len(text.encode("utf-8", errors="surrogatepass")) > MAX_YAML_TEXT_BYTES
    ):
        raise YamlTextError(f"is larger than {MAX_YAML_TEXT_BYTES // (1024 * 1024)} MiB")
    try:
        return _load_one_document(text)
    except _AliasRefused as exc:
        message = f"holds a YAML anchor or alias (line {exc.line}); write each value out"
    except _LimitRefused as exc:
        message = exc.message
    except Exception as exc:  # every error of the read step ends the same way
        # The safe loader raises more than YAMLError: ValueError for
        # ``!!int abc`` or a date that does not exist, AttributeError for an
        # empty ``!!timestamp``, RecursionError for very deep nesting. The
        # reader refuses a NUL byte already when the loader is made.
        line = _error_line(exc) if isinstance(exc, yaml.YAMLError) else ""
        message = f"is not valid YAML{line}"
    raise YamlTextError(message)


def safe_yaml_load(text: str | bytes, *, default: Any = None) -> Any:
    """Read one YAML document like ``yaml.safe_load``, with the limits of :func:`load_yaml_text`.

    Text with no document (empty, or only comments) reads as *default*.
    Bytes must be UTF-8.

    Raises:
        YamlTextError: As :func:`load_yaml_text`, and for bytes that are not
            UTF-8.
        TypeError: *text* is not ``str`` or ``bytes``.
    """
    if isinstance(text, bytes):
        if len(text) > MAX_YAML_TEXT_BYTES:
            raise YamlTextError(f"is larger than {MAX_YAML_TEXT_BYTES // (1024 * 1024)} MiB")
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError:
            raise YamlTextError("is not UTF-8 text") from None
    if not isinstance(text, str):
        raise TypeError(f"YAML text must be str or bytes, not {type(text).__name__}")
    has_document, value = load_yaml_text(text)
    return value if has_document else default
