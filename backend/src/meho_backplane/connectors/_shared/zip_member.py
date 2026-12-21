# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Read one member of a ZIP archive from a caller or a vendor, with limits.

A ZIP member can unpack to a thousand times its packed size, and Python's
``zipfile`` caps only the output of deflate: a small LZMA, bzip2 or
Zstandard member can fill memory in one read. :func:`read_zip_member_bounded`
(the connector kit exports it, with :class:`ZipReadError`) reads one member
of an archive held in memory:

* It refuses an archive over :data:`MAX_ZIP_ARCHIVE_BYTES` or with more than
  :data:`MAX_ZIP_ENTRIES` entries (counted before ``zipfile`` reads the
  entry list).
* It reads only a plain file, stored or packed with deflate. It refuses an
  encrypted member, a folder, a link or a device, and a name with ``..``, a
  leading ``/``, a ``\\`` or a NUL.
* It unpacks deflate itself with a hard cap on the output: a member over
  :data:`MAX_ZIP_MEMBER_BYTES`, or over :data:`MAX_ZIP_RATIO` times its
  packed size (from 64 KiB up), is refused. The sizes the archive states
  are never trusted: the data must have exactly the stated size and
  checksum, so a false size cannot cut the member short.

Every failure is a :class:`ZipReadError` with fixed text. It never quotes a
member name or the data.
"""

from __future__ import annotations

import io
import stat
import struct
import zipfile
import zlib
from typing import Final

__all__ = [
    "MAX_ZIP_ARCHIVE_BYTES",
    "MAX_ZIP_ENTRIES",
    "MAX_ZIP_MEMBER_BYTES",
    "MAX_ZIP_RATIO",
    "ZipReadError",
    "read_zip_member_bounded",
]

#: The largest archive, in bytes.
MAX_ZIP_ARCHIVE_BYTES: Final[int] = 50 * 1024 * 1024
#: The most entries in one archive.
MAX_ZIP_ENTRIES: Final[int] = 1_000
#: The largest unpacked member, in bytes.
MAX_ZIP_MEMBER_BYTES: Final[int] = 10 * 1024 * 1024
#: The most times a member may unpack to its packed size.
MAX_ZIP_RATIO: Final[int] = 100

#: The start of each entry in the ZIP entry list, and of each member.
_CENTRAL_MARK: Final[bytes] = b"PK\x01\x02"
_LOCAL_MARK: Final[bytes] = b"PK\x03\x04"
#: Of a member's own header: its mark, and the lengths of name and extra field.
_LOCAL_HEADER: Final[struct.Struct] = struct.Struct("<4s22xHH")
#: A member up to this size passes the ratio check: a small file of one
#: repeated byte packs far more than 100 times, and cannot hurt.
_RATIO_GRACE_BYTES: Final[int] = 64 * 1024


class ZipReadError(ValueError):
    """MEHO could not read the ZIP member, or the archive is over a limit."""


def read_zip_member_bounded(archive: bytes, member: str) -> bytes:
    """Return the unpacked bytes of the member named *member* of *archive*.

    Raises:
        ZipReadError: The archive is broken, encrypted or over a limit; it
            has no member, or more than one member, named *member*; or the
            member is not a plain file, or uses another packing method.
        TypeError: *archive* is not ``bytes`` or *member* is not ``str``.
    """
    if not isinstance(archive, bytes | bytearray | memoryview):
        raise TypeError(f"a ZIP archive must be bytes, not {type(archive).__name__}")
    if not isinstance(member, str):
        raise TypeError(f"a ZIP member name must be str, not {type(member).__name__}")
    if len(archive) > MAX_ZIP_ARCHIVE_BYTES:
        raise ZipReadError(f"the ZIP archive is larger than {MAX_ZIP_ARCHIVE_BYTES} bytes")
    data = bytes(archive)
    # Each entry starts with this mark, so the count is at least the entry
    # count. Checked before zipfile reads the entry list, which costs
    # memory for each entry.
    if data.count(_CENTRAL_MARK) > MAX_ZIP_ENTRIES:
        raise ZipReadError(f"the ZIP archive has more than {MAX_ZIP_ENTRIES} entries")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            info = _pick_member(zf, member)
            packed = _packed_bytes(data, info)
        return _unpack(info, packed)
    except ZipReadError:
        raise
    except Exception:
        # zipfile, zlib and struct errors can quote a member name.
        raise ZipReadError("the ZIP archive is broken") from None


def _pick_member(zf: zipfile.ZipFile, member: str) -> zipfile.ZipInfo:
    entries = zf.infolist()
    if len(entries) > MAX_ZIP_ENTRIES:
        raise ZipReadError(f"the ZIP archive has more than {MAX_ZIP_ENTRIES} entries")
    matches = [info for info in entries if info.filename == member]
    if not matches:
        raise ZipReadError("the ZIP archive has no member of that name")
    if len(matches) > 1:
        raise ZipReadError("the ZIP archive has more than one member of that name")
    info = matches[0]
    if not _is_safe_name(info.orig_filename):
        raise ZipReadError("the ZIP member name is not a plain relative path")
    if info.flag_bits & 0x1:
        raise ZipReadError("the ZIP member is encrypted")
    if info.is_dir() or not _is_plain_file(info):
        raise ZipReadError("the ZIP member is not a plain file")
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise ZipReadError("the ZIP member is packed with a method other than stored or deflate")
    return info


def _is_safe_name(name: str) -> bool:
    """False for a name with a ``..`` part, a leading ``/``, a ``\\`` or a NUL."""
    if name.startswith("/") or "\\" in name or "\x00" in name:
        return False
    return ".." not in name.split("/")


def _is_plain_file(info: zipfile.ZipInfo) -> bool:
    """False for a member whose Unix mode says link, folder, device or the like.

    A mode with no type (``0o600``, as Python's ``zipfile`` writes it) is a file.
    """
    return stat.S_IFMT(info.external_attr >> 16) in (0, stat.S_IFREG)


def _packed_bytes(data: bytes, info: zipfile.ZipInfo) -> bytes:
    """The packed bytes of *info*, found through its own header in *data*."""
    start = info.header_offset
    header = data[start : start + _LOCAL_HEADER.size]
    if len(header) != _LOCAL_HEADER.size:
        raise ZipReadError("the ZIP archive is broken")
    signature, name_len, extra_len = _LOCAL_HEADER.unpack(header)
    if signature != _LOCAL_MARK:
        raise ZipReadError("the ZIP archive is broken")
    name_at = start + _LOCAL_HEADER.size
    name = data[name_at : name_at + name_len]
    if name.decode("utf-8" if info.flag_bits & 0x800 else "cp437") != info.orig_filename:
        raise ZipReadError("the ZIP archive is broken")
    begin = name_at + name_len + extra_len
    packed = data[begin : begin + info.compress_size]
    if len(packed) != info.compress_size:
        raise ZipReadError("the ZIP archive is broken")
    return packed


def _unpack(info: zipfile.ZipInfo, packed: bytes) -> bytes:
    """Unpack *packed*; never make more than one byte over the limits."""
    limit = min(MAX_ZIP_MEMBER_BYTES, max(_RATIO_GRACE_BYTES, len(packed) * MAX_ZIP_RATIO))
    if info.compress_type == zipfile.ZIP_STORED:
        out = packed
    else:
        unpacker = zlib.decompressobj(-zlib.MAX_WBITS)
        out = unpacker.decompress(packed, limit + 1)
        if len(out) <= limit and not unpacker.eof:
            raise ZipReadError("the ZIP archive is broken")
    if len(out) > MAX_ZIP_MEMBER_BYTES:
        raise ZipReadError(f"the ZIP member unpacks to more than {MAX_ZIP_MEMBER_BYTES} bytes")
    if len(out) > limit:
        raise ZipReadError(
            f"the ZIP member unpacks to more than {MAX_ZIP_RATIO} times its packed size"
        )
    if len(out) != info.file_size or zlib.crc32(out) != info.CRC:
        raise ZipReadError("the ZIP member does not match the size or checksum the archive states")
    return out
