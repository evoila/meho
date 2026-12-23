# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find the secret part of a chat webhook address in text.

An incoming webhook address of Slack, Teams or Mattermost is a key: who
has it can post to the channel. The key is in the path, so no parameter
name points to it. Two rules find it:

* On a host that serves only such addresses (``hooks.slack.com``, the
  Teams Workflows and the retired Teams hosts), everything after the host
  is secret.
* On any host, the long key after ``/hooks/`` (Mattermost runs on the
  customer's own host name), and a Slack path without its host.

The address is found with or without ``https://``, with JSON escapes
(``\\/``, ``\\u0026``) and percent-encoded inside another link. The scan is
linear.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = ["webhook_spans"]

_SLASH: Final = r"(?:\\{0,4}/|%(?:25){0,3}2F)"
#: The rest of an address, up to white space, a quote or an angle bracket. A
#: backslash belongs to it only as a JSON escape of ``/`` or ``&``. A rest
#: that is hidden already is not found again.
_REST: Final = r"(?!\[REDACTED:url_secret\])(?:[^\s\"'<>\\]|\\{1,4}(?=/|u00))+"

_WEBHOOK: Final = re.compile(
    r"(?:hooks\.slack(?:-gov)?\.com"
    r"|\.environment\.api\.powerplatform\.com"
    r"|\.logic\.azure\.com"
    r"|webhook\.office\.com"
    r"|outlook\.office(?:365)?\.com(?=" + _SLASH + r"webhook))"
    r"\.?(?:(?::|%(?:25){0,3}3A)[0-9]{1,5})?" + _SLASH + r"(?P<rest>" + _REST + r")"
    r"|(?:/|2F)hooks" + _SLASH + r"(?P<key>[A-Za-z0-9]{20,})"
    r"|(?:/|2F)services"
    + _SLASH
    + r"(?P<slack>T[A-Z0-9]{6,20}"
    + _SLASH
    + r"B[A-Z0-9]{6,20}"
    + _SLASH
    + r"[A-Za-z0-9]{16,})",
    re.IGNORECASE,
)


def webhook_spans(text: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` of the secret part of each address, left to right."""
    return [
        match.span(match.lastgroup)
        for match in _WEBHOOK.finditer(text)
        if match.lastgroup is not None
    ]
