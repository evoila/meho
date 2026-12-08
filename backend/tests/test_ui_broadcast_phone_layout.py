# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The broadcast page responsive layout (#6000 + usability pass).

* Each feed row renders full-width wrapped prose (never crushed into a
  narrow truncated column) and expands its full metadata + Audit pivots
  on BOTH phone and desktop.
* The filter bar folds away behind a "Filters" button below ``md``, so
  the newest announcements sit at the top of the screen on a phone.
* The sidebar starts closed on a narrow screen, so a phone shows the page
  and not the menu.
"""

from __future__ import annotations

import re

import respx

from tests.test_ui_broadcast_feed import (  # noqa: F401 -- the three fixtures are autouse
    _TENANT_A,
    _authenticated_client,
    _bff_env,
    _empty_backlog_prelude_by_default,
    _seed_session_sync,
    _ui_operator_role,
)


def _feed_page() -> str:
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/broadcast")
    assert response.status_code == 200, response.text
    return response.text


def _row_template(body: str) -> str:
    """The server-authored event row inside the feed's ``x-for`` template."""
    feed = body.split('id="broadcast-feed"', 1)[1]
    return feed.split('<template x-for="ev in visibleEvents"', 1)[1].split("</li>", 1)[0]


def test_feed_rows_render_full_wrapped_prose_without_narrow_truncation() -> None:
    row = _row_template(_feed_page())

    assert 'x-text="ev.activity"' in row
    assert "[overflow-wrap:anywhere]" in row
    assert "whitespace-pre-wrap" in row
    assert "x-html" not in row


def test_announcement_rows_expand_details_on_both_phone_and_desktop() -> None:
    row = _row_template(_feed_page())

    assert "detailsOpen: false" in row
    assert 'x-on:click="detailsOpen = !detailsOpen"' in row
    button = re.search(r'<button[^>]*aria-label="Announcement details"[^>]*>', row)
    assert button is not None
    # Details toggle works on desktop AND phone (never hidden behind sm:hidden).
    assert "sm:hidden" not in button.group(0)
    assert ":aria-expanded=" in button.group(0)

    details = row.split("data-announcement-details", 1)[0].rsplit("<div", 1)[1]
    assert "sm:hidden" not in details
    assert 'x-show="detailsOpen"' in details
    body = row.split("data-announcement-details", 1)[1]
    assert "announcementMeta(ev)" in body
    assert "formatUtcTs(ev.ts)" in body
    assert "auditUrlForWorkRef" in body


def test_filters_fold_behind_a_button_on_a_phone() -> None:
    body = _feed_page()

    form = body.split('aria-label="Filter agent announcements"', 1)[0].rsplit("<form", 1)[1]
    assert "filtersOpen: false" in form
    toggle = body.split('aria-controls="broadcast-filter-fields"', 1)[0].rsplit("<button", 1)[1]
    assert "md:hidden" in toggle
    fields = body.split('id="broadcast-filter-fields"', 1)[1].split(">", 1)[0]
    assert ":class=\"filtersOpen ? '' : 'max-md:hidden'\"" in fields
    # Without JavaScript the fields stay visible: no static hidden class.
    static_class = re.search(r'(?<![:\w-])class="([^"]*)"', fields)
    assert static_class is not None
    assert "hidden" not in static_class.group(1)


def test_sidebar_starts_closed_on_a_narrow_screen() -> None:
    body = _feed_page()

    init = body.split("init() {", 1)[1].split("},", 1)[0]
    narrow_check = (
        "if (!window.matchMedia('(min-width: 64rem)').matches) "
        "{ this.sidebarOpen = false; return; }"
    )
    assert narrow_check in init
    # The saved choice is read only after the narrow-screen check.
    assert init.index(narrow_check) < init.index("localStorage.getItem('meho.sidebar')")
