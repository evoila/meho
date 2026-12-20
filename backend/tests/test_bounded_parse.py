# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The YAML and ZIP readers with limits of the connector kit.

``safe_yaml_load`` and ``read_zip_member_bounded`` must refuse a small input
that stands for a huge one (an alias bomb, deep nesting, a ZIP member that
unpacks a thousand times), refuse it fast, and raise one error type with a
message that never quotes the input. Normal input must read as before.
The size, alias and error-text cases that ``load_yaml_text`` already had
are in ``test_connectors_yaml_error_text.py``.
"""

from __future__ import annotations

import io
import random
import stat
import struct
import time
import warnings
import zipfile
import zlib
from typing import Any

import meho_connector_kit as kit
import pytest
import yaml

from meho_backplane.connectors._shared import zip_member
from meho_backplane.connectors._shared.yaml_text import (
    MAX_YAML_DEPTH,
    MAX_YAML_TEXT_BYTES,
    MAX_YAML_VALUES,
    YamlTextError,
    safe_yaml_load,
)
from meho_backplane.connectors._shared.zip_member import (
    MAX_ZIP_ARCHIVE_BYTES,
    MAX_ZIP_ENTRIES,
    MAX_ZIP_MEMBER_BYTES,
    ZipReadError,
    read_zip_member_bounded,
)
from meho_backplane.connectors.github.workflow_check import workflow_events
from meho_backplane.connectors.kubernetes.kubeconfig import parse_kubeconfig_yaml

#: Made up; must never show in an error message.
_CANARY = "madeupParseCanary4711"

#: Five levels of ten aliases each: 1 KB of text, 100 000 values written out.
_ALIAS_BOMB = (
    f"a: &a [{_CANARY}, x, x, x, x, x, x, x, x, x]\n"
    "b: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
    "c: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b, *b]\n"
    "d: &d [*c, *c, *c, *c, *c, *c, *c, *c, *c, *c]\n"
    "e: &e [*d, *d, *d, *d, *d, *d, *d, *d, *d, *d]\n"
    "f: [*e, *e, *e, *e, *e, *e, *e, *e, *e, *e]\n"
)


def _refused_fast(text: str | bytes, match: str, seconds: float = 2.0) -> YamlTextError:
    start = time.monotonic()
    with pytest.raises(YamlTextError, match=match) as info:
        safe_yaml_load(text)
    assert time.monotonic() - start < seconds
    assert _CANARY not in str(info.value)
    assert info.value.__cause__ is None
    return info.value


# --- safe_yaml_load ---------------------------------------------------------


def test_alias_bomb_is_refused() -> None:
    _refused_fast(_ALIAS_BOMB, "anchor or alias")


def test_one_large_value_named_by_many_aliases_is_refused() -> None:
    # 40 aliases of one 500 KB value stand for 20 MB once written out, for
    # example into an answer or an audit row.
    text = f"a: &a {_CANARY}{'x' * 500_000}\nb: [{', '.join(['*a'] * 40)}]\n"
    assert len(text) < MAX_YAML_TEXT_BYTES
    _refused_fast(text, "anchor or alias")


def test_merge_key_is_refused() -> None:
    _refused_fast("base: &b {a: 1}\nother:\n  <<: *b\n", "anchor or alias")


@pytest.mark.parametrize(
    "text",
    ["[" * 100_000, "{a: " * 100_000, "".join(f"{' ' * i}- \n" for i in range(200))],
    ids=["flow-list", "flow-map", "block-list"],
)
def test_deep_nesting_is_refused_without_recursion_error(text: str) -> None:
    _refused_fast(text, f"deeper than {MAX_YAML_DEPTH} levels")


def test_nesting_at_the_limit_reads() -> None:
    text = "[" * (MAX_YAML_DEPTH - 1) + "1" + "]" * (MAX_YAML_DEPTH - 1)
    value = safe_yaml_load(text)
    for _ in range(MAX_YAML_DEPTH - 1):
        value = value[0]
    assert value == 1


def test_nesting_one_over_the_limit_is_refused() -> None:
    _refused_fast("[" * MAX_YAML_DEPTH + "1" + "]" * MAX_YAML_DEPTH, "deeper than")


def test_too_many_values_is_refused() -> None:
    text = "[" + ",".join(["1"] * MAX_YAML_VALUES) + "]"
    assert len(text) < MAX_YAML_TEXT_BYTES
    # The pure-Python parser needs a few seconds to read this many values.
    _refused_fast(text, f"more than {MAX_YAML_VALUES} values", seconds=30.0)


def test_values_up_to_the_limit_read() -> None:
    # The list itself is one value.
    assert safe_yaml_load("[" + ",".join(["1"] * (MAX_YAML_VALUES - 1)) + "]") == [1] * (
        MAX_YAML_VALUES - 1
    )


def test_counts_start_again_on_each_call() -> None:
    text = "[" + ",".join(["1"] * (MAX_YAML_VALUES // 2)) + "]"
    for _ in range(3):
        assert len(safe_yaml_load(text)) == MAX_YAML_VALUES // 2


@pytest.mark.parametrize("as_bytes", [False, True], ids=["str", "bytes"])
def test_oversize_text_is_refused(as_bytes: bool) -> None:
    text = "a: " + "x" * MAX_YAML_TEXT_BYTES
    _refused_fast(text.encode() if as_bytes else text, "larger than 1 MiB")


def test_size_limit_counts_utf8_bytes() -> None:
    # Under the limit in characters, over it in UTF-8 bytes.
    _refused_fast("a: " + "\u00e9" * (MAX_YAML_TEXT_BYTES // 2 + 1), "larger than")


def test_bytes_that_are_not_utf8_are_refused() -> None:
    _refused_fast(b"a: \xff\xfe" + _CANARY.encode(), "not UTF-8")


@pytest.mark.parametrize("text", [None, 12, {"a": 1}, ["a"], bytearray(b"a: 1")])
def test_wrong_type_is_refused(text: Any) -> None:
    with pytest.raises(TypeError):
        safe_yaml_load(text)


@pytest.mark.parametrize(
    "text",
    [
        f"a: [1, {_CANARY}",
        f"a: *{_CANARY}",
        f"token: !!int {_CANARY}\n",
        f"token: !!python/object:os.system {_CANARY}\n",
        f"---\n{_CANARY}\n---\nb\n",
        f"a: {_CANARY}\x00",
    ],
    ids=["broken", "alias", "bad-int", "python-tag", "two-documents", "nul"],
)
def test_bad_yaml_is_refused_without_quoting_it(text: str) -> None:
    _refused_fast(text, "YAML")


@pytest.mark.parametrize("text", ["", "# only a comment\n", "\n\n"])
def test_text_with_no_document_reads_as_the_default(text: str) -> None:
    assert safe_yaml_load(text) is None
    assert safe_yaml_load(text, default={}) == {}
    assert safe_yaml_load(text.encode(), default=[]) == []


@pytest.mark.parametrize(
    "text",
    [
        "a: 1\nb: [x, y]\nc: {d: true, e: null}\n",
        "- 1\n- 2.5\n- '3'\n- 2001-12-14\n",
        "on: push\njobs: {build: {runs-on: ubuntu-latest}}\n",
        "\ufeffa: 1\n",
        "just text",
    ],
)
def test_normal_yaml_reads_like_safe_load(text: str) -> None:
    assert safe_yaml_load(text) == yaml.safe_load(text)
    assert safe_yaml_load(text.encode()) == yaml.safe_load(text)


# --- read_zip_member_bounded ---------------------------------------------------


def _zip(members: dict[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _patch_headers(data: bytes, local_at: int, central_at: int, fmt: str, value: int) -> bytes:
    """Set one field in the local and the central header of the only member."""
    out = bytearray(data)
    struct.pack_into(fmt, out, out.find(b"PK\x03\x04") + local_at, value)
    struct.pack_into(fmt, out, out.find(b"PK\x01\x02") + central_at, value)
    return bytes(out)


def test_member_reads() -> None:
    archive = _zip({"spec.json": b'{"openapi": "3.1.0"}', "other": b"x"})
    assert read_zip_member_bounded(archive, "spec.json") == b'{"openapi": "3.1.0"}'
    assert read_zip_member_bounded(bytearray(archive), "other") == b"x"


def test_small_member_that_packs_well_reads() -> None:
    assert read_zip_member_bounded(_zip({"a": b" " * 60_000}), "a") == b" " * 60_000


def test_ratio_bomb_is_refused() -> None:
    archive = _zip({"bomb": b"\0" * (5 * 1024 * 1024)})
    assert len(archive) < 10_000
    with pytest.raises(ZipReadError, match="100 times"):
        read_zip_member_bounded(archive, "bomb")


def test_member_over_the_size_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(zip_member, "MAX_ZIP_MEMBER_BYTES", 1000)
    archive = _zip({"big": bytes(range(256)) * 100}, method=zipfile.ZIP_STORED)
    with pytest.raises(ZipReadError, match="more than 1000 bytes"):
        read_zip_member_bounded(archive, "big")


def test_member_over_the_real_size_limit_is_refused_while_unpacking() -> None:
    # 11 MiB of random letters packs about two times, so only the size limit stops it.
    letters = bytes(ord("a") + n % 16 for n in range(256))
    data = random.Random(4).randbytes(11 * 1024 * 1024).translate(letters)
    archive = _zip({"big": data})
    assert len(archive) * 100 > len(data) > MAX_ZIP_MEMBER_BYTES
    with pytest.raises(ZipReadError, match=f"more than {MAX_ZIP_MEMBER_BYTES} bytes"):
        read_zip_member_bounded(archive, "big")


def test_archive_over_the_size_limit_is_refused() -> None:
    archive = _zip({"a": b"x"}) + bytes(MAX_ZIP_ARCHIVE_BYTES)
    with pytest.raises(ZipReadError, match="larger than"):
        read_zip_member_bounded(archive, "a")


def test_archive_with_too_many_entries_is_refused() -> None:
    archive = _zip({f"f{n}": b"" for n in range(MAX_ZIP_ENTRIES + 1)})
    with pytest.raises(ZipReadError, match=f"more than {MAX_ZIP_ENTRIES} entries"):
        read_zip_member_bounded(archive, "f0")


def test_archive_with_entries_at_the_limit_reads() -> None:
    archive = _zip({f"f{n}": b"" for n in range(MAX_ZIP_ENTRIES)})
    assert read_zip_member_bounded(archive, "f0") == b""


def test_missing_member_is_refused() -> None:
    with pytest.raises(ZipReadError, match="no member"):
        read_zip_member_bounded(_zip({"a": b"x"}), "b")


def test_duplicate_member_name_is_refused() -> None:
    buf = io.BytesIO()
    with warnings.catch_warnings(), zipfile.ZipFile(buf, "w") as zf:
        warnings.simplefilter("ignore")
        zf.writestr("a", b"first")
        zf.writestr("a", b"second")
    with pytest.raises(ZipReadError, match="more than one"):
        read_zip_member_bounded(buf.getvalue(), "a")


def test_encrypted_member_is_refused() -> None:
    archive = _patch_headers(_zip({"a": b"x"}), 6, 8, "<H", 0x1)
    with pytest.raises(ZipReadError, match="encrypted"):
        read_zip_member_bounded(archive, "a")


def test_unknown_compression_is_refused() -> None:
    archive = _patch_headers(_zip({"a": b"x"}), 8, 10, "<H", 99)
    with pytest.raises(ZipReadError):
        read_zip_member_bounded(archive, "a")


_OTHER_METHODS = [
    zipfile.ZIP_BZIP2,
    zipfile.ZIP_LZMA,
    *([zipfile.ZIP_ZSTANDARD] if hasattr(zipfile, "ZIP_ZSTANDARD") else []),
]


@pytest.mark.parametrize("method", _OTHER_METHODS)
def test_member_packed_with_another_method_is_refused(method: int) -> None:
    # These unpackers take no output cap: a small bomb would fill memory.
    archive = _zip({"bomb": b"\0" * (20 * 1024 * 1024)}, method=method)
    with pytest.raises(ZipReadError, match="other than stored or deflate"):
        read_zip_member_bounded(archive, "bomb")


def test_member_whose_size_lies_is_refused() -> None:
    # The headers claim 1000 bytes; the data unpacks to 200 000.
    archive = _patch_headers(_zip({"a": b"A" * 200_000}), 22, 24, "<I", 1000)
    with pytest.raises(ZipReadError):
        read_zip_member_bounded(archive, "a")


def test_member_whose_size_and_checksum_lie_is_refused_not_cut_short() -> None:
    # The headers claim the first 1000 bytes, with their checksum; the data
    # unpacks to 200 000. zipfile would return the 1000 bytes.
    data = random.Random(0).randbytes(200_000)
    archive = _patch_headers(_zip({"a": data}), 22, 24, "<I", 1000)
    archive = _patch_headers(archive, 14, 16, "<I", zlib.crc32(data[:1000]))
    with pytest.raises(ZipReadError, match="size or checksum"):
        read_zip_member_bounded(archive, "a")


def test_member_whose_checksum_lies_is_refused() -> None:
    archive = _patch_headers(_zip({"a": b"x" * 100}), 14, 16, "<I", 12345)
    with pytest.raises(ZipReadError, match="size or checksum"):
        read_zip_member_bounded(archive, "a")


@pytest.mark.parametrize("method", [zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED])
def test_damaged_member_data_is_refused(method: int) -> None:
    data = random.Random(1).randbytes(5000)
    archive = bytearray(_zip({"a": data}, method=method))
    at = archive.find(b"PK\x03\x04") + 30 + 1 + 10
    archive[at : at + 20] = b"\xff" * 20
    with pytest.raises(ZipReadError):
        read_zip_member_bounded(bytes(archive), "a")


def test_deflate_stream_cut_short_is_refused() -> None:
    data = random.Random(2).randbytes(5000)
    packed = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS).compress(data)  # no flush
    info = zipfile.ZipInfo("a")
    info.compress_type = zipfile.ZIP_STORED
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(info, packed)
    # Mark the member as deflate; the stream has no end.
    archive = _patch_headers(buf.getvalue(), 8, 10, "<H", zipfile.ZIP_DEFLATED)
    with pytest.raises(ZipReadError, match="broken"):
        read_zip_member_bounded(archive, "a")


def test_folder_member_is_refused() -> None:
    with pytest.raises(ZipReadError, match="not a plain file"):
        read_zip_member_bounded(_zip({"d/": b""}), "d/")


@pytest.mark.parametrize("kind", [stat.S_IFLNK, stat.S_IFCHR, stat.S_IFIFO])
def test_link_or_device_member_is_refused(kind: int) -> None:
    info = zipfile.ZipInfo("a")
    info.external_attr = (kind | 0o777) << 16
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(info, b"/etc/passwd")
    with pytest.raises(ZipReadError, match="not a plain file"):
        read_zip_member_bounded(buf.getvalue(), "a")


@pytest.mark.parametrize("name", ["../a", "x/../../a", "/etc/a", "x\\a", ".."])
def test_member_with_an_unsafe_name_is_refused(name: str) -> None:
    buf = io.BytesIO()
    with warnings.catch_warnings(), zipfile.ZipFile(buf, "w") as zf:
        warnings.simplefilter("ignore")
        zf.writestr(zipfile.ZipInfo(name), b"x")
    with pytest.raises(ZipReadError, match="plain relative path"):
        read_zip_member_bounded(buf.getvalue(), name)


def test_member_name_with_nul_is_refused() -> None:
    archive = _zip({"aXb": b"x"}).replace(b"aXb", b"a\0b")
    with pytest.raises(ZipReadError):
        read_zip_member_bounded(archive, "a")


def test_entry_count_is_checked_before_zipfile_reads_the_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = _zip({f"f{n}": b"" for n in range(11)})

    def _must_not_run(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("zipfile read the entry list")

    monkeypatch.setattr(zip_member, "MAX_ZIP_ENTRIES", 10)
    monkeypatch.setattr(zipfile, "ZipFile", _must_not_run)
    with pytest.raises(ZipReadError, match="more than 10 entries"):
        read_zip_member_bounded(archive, "f0")


def test_stored_member_reads() -> None:
    data = random.Random(3).randbytes(70_000)
    assert read_zip_member_bounded(_zip({"a": data}, method=zipfile.ZIP_STORED), "a") == data


def test_member_written_as_a_stream_reads() -> None:
    # A writer that cannot seek puts the sizes after the data (bit 3).
    class _NoSeek(io.RawIOBase):
        def __init__(self) -> None:
            self.data = bytearray()

        def writable(self) -> bool:
            return True

        def write(self, b: Any) -> int:
            self.data += b
            return len(b)

    out = _NoSeek()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf, zf.open("a", "w") as f:
        f.write(b"streamed " * 100)
    assert read_zip_member_bounded(bytes(out.data), "a") == b"streamed " * 100


def test_member_with_zip64_sizes_reads() -> None:
    buf = io.BytesIO()
    with (
        zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf,
        zf.open("a", "w", force_zip64=True) as f,
    ):
        f.write(b"big-ready " * 100)
    assert read_zip_member_bounded(buf.getvalue(), "a") == b"big-ready " * 100


def test_member_after_leading_bytes_reads() -> None:
    # A self-unpacking archive has a program before the ZIP data.
    archive = b"#!/bin/sh\nexit 0\n" + _zip({"a": b"payload"})
    assert read_zip_member_bounded(archive, "a") == b"payload"


@pytest.mark.parametrize("member", [None, b"a", 1])
def test_member_name_of_wrong_type_is_refused(member: Any) -> None:
    with pytest.raises(TypeError):
        read_zip_member_bounded(_zip({"a": b"x"}), member)


@pytest.mark.parametrize(
    "archive",
    [b"", b"not a zip", _zip({"a": b"x" * 5000})[:-30]],
    ids=["empty", "text", "cut-short"],
)
def test_broken_archive_is_refused(archive: bytes) -> None:
    with pytest.raises(ZipReadError):
        read_zip_member_bounded(archive, "a")


@pytest.mark.parametrize("archive", [None, "PK", 12])
def test_archive_of_wrong_type_is_refused(archive: Any) -> None:
    with pytest.raises(TypeError):
        read_zip_member_bounded(archive, "a")


def test_zip_errors_never_quote_the_member() -> None:
    archive = _zip({"a": _CANARY.encode() + b"\0" * (5 * 1024 * 1024)})
    with pytest.raises(ZipReadError) as info:
        read_zip_member_bounded(archive, "a")
    assert _CANARY not in str(info.value)


def _name_differs(archive: bytes) -> bytes:
    """*archive* with the member's own header naming another file."""
    out = bytearray(archive)
    at = out.find(b"PK\x03\x04") + 30
    out[at] = ord("Z")
    return bytes(out)


@pytest.mark.parametrize(
    "damage",
    [
        lambda a: a,
        _name_differs,
        lambda a: a[:-40],
        lambda a: _patch_headers(a, 8, 10, "<H", 99),
    ],
    ids=["missing", "header-name-differs", "cut-short", "unknown-method"],
)
def test_zip_errors_never_quote_a_member_name(damage: Any) -> None:
    archive = damage(_zip({_CANARY: b"x" * 100}))
    asked = "other" if damage is not _name_differs else _CANARY
    for name in (asked, _CANARY):
        try:
            read_zip_member_bounded(archive, name)
        except ZipReadError as error:
            assert _CANARY not in str(error)
            assert error.__cause__ is None


# --- the kit and the connectors use them ---------------------------------------


def test_kit_exports_the_readers() -> None:
    assert kit.safe_yaml_load is safe_yaml_load
    assert kit.YamlTextError is YamlTextError
    assert kit.read_zip_member_bounded is read_zip_member_bounded
    assert kit.ZipReadError is ZipReadError


def test_github_workflow_check_refuses_an_alias_bomb() -> None:
    with pytest.raises(ValueError, match="anchor or alias") as info:
        workflow_events("on: push\n" + _ALIAS_BOMB)
    assert _CANARY not in str(info.value)
    assert info.value.__cause__ is None


def test_github_workflow_check_refuses_deep_nesting() -> None:
    with pytest.raises(ValueError, match="deeper than"):
        workflow_events("on: " + "[" * 10_000)


def test_github_workflow_check_does_not_quote_broken_yaml() -> None:
    with pytest.raises(ValueError, match=r"^the file is not valid YAML \(line 2\)$") as info:
        workflow_events(f"on: push\njobs: [{_CANARY}: x: y\n")
    assert _CANARY not in str(info.value)


def test_github_workflow_check_reads_a_workflow() -> None:
    assert workflow_events("on: [push, issues]\n") == {"push", "issues"}
    assert workflow_events("on:\n  issue_comment: {}\n  push: {}\n") == {"issue_comment", "push"}


def test_kubeconfig_refuses_deep_nesting() -> None:
    with pytest.raises(ValueError, match="deeper than"):
        parse_kubeconfig_yaml("[" * 10_000)
