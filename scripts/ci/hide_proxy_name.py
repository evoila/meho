# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
"""Replace the image proxy's name with ``PROXY`` in test report files.

GitHub hides a secret in the job log only. A test report that CI uploads
(a JUnit XML file, a pytest log) can hold the full name of a test image.
That name starts with the proxy's ``<host>/<project>`` (the repository
secret ``CI_IMAGE_PROXY``). So each test job runs this script on its
reports before it uploads them.

Usage::

    CI_IMAGE_PROXY=<host>/<project> python3 -I hide_proxy_name.py FILE...

The script replaces, in any letter case:

* the whole value, and its host part with and without its port (a host
  with a trailing dot is caught too);
* every address the host resolves to when the script runs (an error text
  of a failed connection can hold one). The script reads them at run time
  and never prints them;
* the project part alone, when it has at least ``MIN_PROJECT_LENGTH``
  characters, so a short common word is never replaced;

each also in URL-encoded form (``/`` as ``%2F``, ``:`` as ``%3A``). It
reads the value as text, never as a pattern. A file that does not exist is
skipped. With an empty ``CI_IMAGE_PROXY`` the script changes nothing. When
the value has no host part, or the host does not resolve, the script
changes nothing and exits 1, so the upload after it does not run. It prints no value and no file content.

Standard library only, so it runs with ``python3 -I`` before or without
the project's environment.
"""

from __future__ import annotations

import os
import re
import socket
import sys
from pathlib import Path
from urllib.parse import quote

REPLACEMENT = b"PROXY"
MIN_PROJECT_LENGTH = 8


def _encoded(text: str) -> set[str]:
    return {text} | {quote(text, safe=safe) for safe in ("", "/", ":")}


def _host(proxy: str) -> str:
    """The host part without its port and without a trailing dot."""
    return proxy.split("/", 1)[0].rsplit(":", 1)[0].rstrip(".")


def addresses_of(host: str) -> set[str]:
    """The addresses ``host`` resolves to now. Raises ``OSError`` when it does not resolve."""
    return {info[4][0].split("%", 1)[0] for info in socket.getaddrinfo(host, None)}


def forms_of(proxy: str, addresses: set[str] = frozenset()) -> list[bytes]:
    """Every text to replace, longest first, so the whole value goes before its host."""
    host_port, _, project = proxy.partition("/")
    # A DNS or connect error names the host without its port.
    names = {proxy, host_port, _host(proxy), *addresses}
    if len(project) >= MIN_PROJECT_LENGTH:
        names.add(project)
    forms: set[str] = set()
    for name in names:
        if name:
            forms |= _encoded(name)
    return sorted((f.encode() for f in forms if f), key=len, reverse=True)


def hide(data: bytes, forms: list[bytes]) -> bytes:
    pattern = re.compile(b"|".join(re.escape(form) for form in forms), re.IGNORECASE)
    return pattern.sub(REPLACEMENT, data)


def main(argv: list[str]) -> int:
    proxy = os.environ.get("CI_IMAGE_PROXY", "").strip()
    if not proxy:
        print("CI_IMAGE_PROXY is empty: the reports stay as they are.")
        return 0
    host = _host(proxy)
    if not host:
        print("CI_IMAGE_PROXY has no host part. The reports stay as they are and must not be uploaded.")
        return 1
    try:
        addresses = addresses_of(host)
    except OSError:
        print(
            "The proxy host does not resolve, so its addresses cannot be hidden. "
            "The reports stay as they are and must not be uploaded."
        )
        return 1
    forms = forms_of(proxy, addresses)
    changed = 0
    for name in argv:
        path = Path(name)
        if not path.is_file():
            continue
        data = path.read_bytes()
        new = hide(data, forms)
        if new != data:
            path.write_bytes(new)
            changed += 1
    print(f"Checked {len(argv)} report path(s); changed {changed} file(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
