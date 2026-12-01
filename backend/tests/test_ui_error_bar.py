# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The shared failed-update message bar on the console's pages.

HTMX does not swap an error response. Its default response handling is
``{code: "[45]..", swap: false, error: true}``, so a 4xx or 5xx leaves the
target exactly as it was -- no swap, no message, nothing. The control looks
like it did nothing, and the obvious response is to use it again, which is
the worst thing to do to a server that is already failing.

The bar comes from the shared package and is the same one the other two
web interfaces load; its behaviour is tested there, in a browser, against
real htmx. These tests check how the console uses it:

* every page loads the script and the stylesheet, in an order that works;
* both files are served out of the installed package, over HTTP, and the
  script mount is registered before the stylesheet one;
* a request the operator did not ask for does not raise a bar at them --
  and the rule for which those are holds for every template, so a poll
  added later cannot quietly start raising bars;
* no page handles htmx's error events itself.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from meho_backplane.ui.paths import shell_css_dir, shell_js_dir, static_mounts, templates_dir
from meho_backplane.ui.static_files import RevalidateStaticFiles

_TEMPLATES = templates_dir()
_HEAD = _TEMPLATES / "_head_assets.html"

_SCRIPT_URL = "/ui/static/shell/js/meho-error-bar.js"
_STYLESHEET_URL = "/ui/static/shell/meho-error-bar.css"

_OPT_OUT = 'data-meho-error-bar="off"'

#: A polled element keeps the bar when something inside it is driven by a
#: click: the opt-out reaches descendants, so silencing the poll would also
#: silence the person's own action. These are the three, by template.
_KEEPS_THE_BAR = {
    "approvals/_history_row.html",
    "approvals/_run_state.html",
    "memory/_cards.html",
}


@pytest.fixture(scope="module")
def static_client() -> TestClient:
    """The real mount table, served. Mirrors ``test_ui_static_assets``."""
    app = FastAPI()
    for prefix, directory in static_mounts():
        app.mount(
            prefix,
            RevalidateStaticFiles(directory=str(directory), check_dir=False),
            name=prefix.strip("/").replace("/", "_"),
        )
    return TestClient(app)


def _templates() -> list[Path]:
    return sorted(_TEMPLATES.rglob("*.html"))


def _markup(path: Path) -> str:
    """The template with its Jinja comments removed.

    Several templates describe their own polling in prose; a scan that
    kept the comments would match the description instead of the element.
    """
    return re.sub(r"\{#.*?#\}", "", path.read_text(encoding="utf-8"), flags=re.S)


def _polling_element(markup: str) -> str | None:
    match = re.search(r"<\w+\b[^>]*?hx-trigger=\"[^\"]*every [^\"]*\"[^>]*>", markup, re.S)
    return match.group(0) if match else None


# --------------------------------------------------------------------
# loading it
# --------------------------------------------------------------------


def test_the_head_block_loads_the_script_and_the_stylesheet() -> None:
    head = _HEAD.read_text(encoding="utf-8")
    assert f'<script src="{_SCRIPT_URL}" defer></script>' in head
    assert f'<link rel="stylesheet" href="{_STYLESHEET_URL}" />' in head


def test_the_script_is_deferred_and_loads_after_htmx() -> None:
    """htmx has to define the events before anything can listen for them.

    ``defer`` preserves document order, so "after" is the order the two
    tags appear in.
    """
    head = _HEAD.read_text(encoding="utf-8")
    assert head.index("vendor/htmx.min.js") < head.index(_SCRIPT_URL)
    tag = re.search(r"<script[^>]*meho-error-bar\.js[^>]*>", head)
    assert tag and "defer" in tag.group(0)


def test_the_stylesheet_comes_after_the_tokens_it_reads() -> None:
    head = _HEAD.read_text(encoding="utf-8")
    assert head.index("evoila-tokens.css") < head.index(_STYLESHEET_URL)


def test_both_files_exist_in_the_installed_package() -> None:
    assert (shell_js_dir() / "meho-error-bar.js").is_file()
    assert (shell_css_dir() / "meho-error-bar.css").is_file()
    assert "meho_backplane" not in shell_js_dir().parts


def test_the_script_mount_is_registered_before_the_stylesheet_one() -> None:
    """Otherwise every script URL is looked up inside ``css/`` and 404s.

    The two directories are siblings inside the package, so the broader
    ``/ui/static/shell`` prefix also matches a script URL -- and a
    Starlette mount miss does not fall through to a later mount.
    """
    prefixes = [prefix for prefix, _ in static_mounts()]
    assert prefixes.index("/ui/static/shell/js") < prefixes.index("/ui/static/shell")


@pytest.mark.parametrize("url", [_SCRIPT_URL, _STYLESHEET_URL])
def test_the_file_is_served_over_http_from_the_shared_package(
    url: str, static_client: TestClient
) -> None:
    """Resolving on disk is not the same as being reachable.

    A mount registered in the wrong order resolves fine and then 404s,
    which is exactly the failure the order test above guards against --
    this is the same guard from the browser's side.
    """
    response = static_client.get(url)

    assert response.status_code == 200, url
    name = url.rsplit("/", 1)[-1]
    on_disk = (shell_js_dir() if name.endswith(".js") else shell_css_dir()) / name
    assert response.content == on_disk.read_bytes()


# --------------------------------------------------------------------
# a request nobody asked for
# --------------------------------------------------------------------


def test_every_poll_without_an_action_inside_it_turns_the_bar_off() -> None:
    """A timer is not a person: its failure says so in place, not in a bar.

    The console refreshes a dozen fragments on a timer. A bar for each
    failed poll during an outage would bury the page in messages, which
    is worse than the dead control this fixes.
    """
    checked = 0
    for path in _templates():
        markup = _markup(path)
        element = _polling_element(markup)
        if element is None:
            continue
        name = path.relative_to(_TEMPLATES).as_posix()
        if name in _KEEPS_THE_BAR:
            continue
        checked += 1
        assert _OPT_OUT in element, f"{name}: a polling element with no opt-out"
    assert checked >= 10, "the scan stopped finding the polling elements"


@pytest.mark.parametrize("name", sorted(_KEEPS_THE_BAR))
def test_a_poll_wrapped_around_an_action_keeps_the_bar(name: str) -> None:
    """The opt-out reaches descendants, so silencing these costs too much.

    Each of these polls holds something the operator drives themselves --
    a link that opens the approvals modal, a bulk form. Turning the bar
    off on the wrapper would also silence that, and a person who sees
    nothing happen does it again. The 30s or 60s of noise is the lesser
    cost.
    """
    markup = _markup(_TEMPLATES / name)
    element = _polling_element(markup)
    assert element is not None, f"{name} no longer polls"
    assert _OPT_OUT not in element, f"{name}: silencing this would silence an action inside it"
    assert re.search(r"<(?:button|a|form)\b[^>]*hx-(?:get|post|delete|put)=", markup, re.S), (
        f"{name}: nothing driven by the operator inside it any more -- "
        "if that is deliberate, it can take the opt-out now"
    )


def test_the_refreshing_cards_turn_the_bar_off() -> None:
    """``recent-ops-refresh.js`` polls these and marks the card itself.

    It listens for the same error events without cancelling them, so
    without the opt-out an outage would raise a bar every few seconds on
    top of the card already saying so.
    """
    carrying = {
        path.relative_to(_TEMPLATES).as_posix()
        for path in _templates()
        if "data-recent-ops-refresh" in _markup(path)
    }
    assert carrying, "the refreshing cards are gone"
    for name in carrying:
        element = re.search(
            r"<\w+\b[^>]*data-recent-ops-refresh[^>]*>", _markup(_TEMPLATES / name), re.S
        )
        assert element and _OPT_OUT in element.group(0), name


def test_no_page_handles_htmx_error_events_itself() -> None:
    """One answer to a failed update, not one per page.

    ``session-expiry.js`` is the deliberate exception and lives in the
    scripts, not a template: it cancels at ``htmx:beforeOnLoad``, which
    stops htmx before any error event fires, so its 401 and CSRF banners
    and this bar never both appear.
    """
    for path in _templates():
        markup = _markup(path)
        for event in ("responseError", "sendError", "htmx:timeout", "swapError"):
            assert event not in markup, f"{path.name} handles {event} itself"
