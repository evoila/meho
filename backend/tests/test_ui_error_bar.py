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
from meho_backplane.ui.templating import get_jinja_env

_TEMPLATES = templates_dir()
_HEAD = _TEMPLATES / "_head_assets.html"

_SCRIPT_URL = "/ui/static/shell/js/meho-error-bar.js"
_STYLESHEET_URL = "/ui/static/shell/meho-error-bar.css"

_OPT_OUT = 'data-meho-error-bar="off"'

#: A polled element keeps the bar when something inside it is driven by a
#: click and cannot be told apart from the poll: the opt-out reaches
#: descendants, so silencing one silences the other.
#:
#: Only one element is in that position. The three run-state templates look
#: like it and are not: each polls only while the run is live, and its links
#: appear only once polling has stopped, so the opt-out goes inside the
#: polling branch and both states are right. ``_CONDITIONAL`` holds those,
#: and the rendering tests below check each state separately.
_KEEPS_THE_BAR = {"memory/_cards.html", "approvals/_history_row.html"}

#: Polled only while a run is live; the opt-out lives inside that branch.
_CONDITIONAL = {
    "approvals/_run_state.html",
    "operations/_run_state.html",
}

#: Elements refetched by one of the console's JavaScript timers rather than
#: by ``hx-trigger="every Ns"``. ``approvals-bell.js`` fires
#: ``meho:approval-badge-poll`` every five seconds; the badge listens for it
#: directly, and ``run-notices.js`` listens for the same event and asks
#: ``GET /ui/runs/notices`` with the notices box as its source. A scan for
#: ``every Ns`` alone does not see either of them.
_TIMER_DRIVEN = ("{{ id_prefix }}-approvals-badge", "meho-run-notices-poll")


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
        if name in _KEEPS_THE_BAR or name in _CONDITIONAL:
            continue
        checked += 1
        assert _OPT_OUT in element, f"{name}: a polling element with no opt-out"
    assert checked >= 9, "the scan stopped finding the polling elements"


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


def test_a_timer_driven_element_turns_the_bar_off() -> None:
    """A poll does not have to say ``every Ns`` to be a poll.

    ``approvals-bell.js`` runs one 5s timer for the whole shell and fires
    ``meho:approval-badge-poll``; the badge listens for that event, and
    ``run-notices.js`` listens for the same one and asks for the notices
    with its box as the source. Neither is matched by a scan for
    ``hx-trigger="every Ns"``, and an outage would otherwise put a message
    in front of the operator every five seconds on an idle page.
    """
    markup = _markup(_TEMPLATES / "base.html")
    for marker in _TIMER_DRIVEN:
        element = re.search(r"<\w+\b[^>]*" + re.escape(marker) + r"[^>]*>", markup, re.S)
        assert element, f"{marker} is gone from base.html"
        assert _OPT_OUT in element.group(0), marker


def test_the_shell_timer_still_drives_only_those_two() -> None:
    """A third listener on the timer event would need the same decision.

    This fails when one is added, rather than letting it quietly start
    raising a bar every five seconds.
    """
    scripts = (_TEMPLATES.parent / "static" / "src" / "app").glob("*.js")
    listeners = {
        path.name
        for path in scripts
        if 'addEventListener("meho:approval-badge-poll"' in path.read_text(encoding="utf-8")
    }
    assert listeners == {"run-notices.js"}
    assert "meho:approval-badge-poll" in _markup(_TEMPLATES / "base.html")


@pytest.mark.parametrize("name", sorted(_CONDITIONAL))
def test_the_opt_out_sits_inside_the_polling_branch(name: str) -> None:
    """Silent while it polls, loud once the links appear.

    Each of these cards polls only while its run is live. Its links --
    "Review in approvals", the waiting-request link -- render only after
    polling stops. An opt-out outside the branch would silence those
    clicks; one inside it is right in both states.
    """
    markup = _markup(_TEMPLATES / name)
    branch = re.search(r"\{%\s*if[^%]*polling\s*%\}(.*?)\{%\s*(?:else|endif)\s*%\}", markup, re.S)
    assert branch, f"{name} no longer polls conditionally"
    assert _OPT_OUT in branch.group(1), f"{name}: the opt-out is not inside the polling branch"
    # And nowhere else on the element, which would silence both states.
    assert markup.count(_OPT_OUT) == 1, f"{name}: a second opt-out outside the branch"


@pytest.mark.parametrize(
    ("name", "context"),
    [
        ("operations/_run_state.html", {"poll_seconds": 3, "error_message": None}),
        ("approvals/_run_state.html", {"poll_seconds": 3}),
    ],
)
def test_a_polling_card_is_silent_and_a_finished_one_is_not(
    name: str, context: dict[str, object]
) -> None:
    """Rendered, not read off the source: both states of the real template.

    The finished branch pulls in the result partial, which wants a whole
    run envelope this test has no business building, so it gets a stand-in
    that answers to anything. What is asserted is the attribute on the
    wrapper element, which depends on none of that.
    """
    template = get_jinja_env().get_template(name)

    class _Run:
        run_id = "11111111-1111-1111-1111-111111111111"
        op_id = "demo.op"
        state = "running"
        polling = True
        result_state = "executed"
        outcome = None

    class _Request:
        id = "22222222-2222-2222-2222-222222222222"
        op_id = "demo.op"

    class _Anything:
        """Answers to any attribute, item or call, and renders as nothing."""

        def __getattr__(self, _name: str) -> _Anything:
            return self

        def __getitem__(self, _key: object) -> _Anything:
            return self

        def __call__(self, *_a: object, **_k: object) -> _Anything:
            return self

        def __bool__(self) -> bool:
            return False

        def __str__(self) -> str:
            return ""

    run = _Run()
    extra = {"envelope": _Anything(), "result": _Anything()}
    while_polling = template.render(run=run, request=_Request(), live=run, **extra, **context)
    assert _OPT_OUT in while_polling, f"{name}: a poll nobody asked for still speaks"

    run.state, run.polling = "finished", False
    when_finished = template.render(run=run, request=_Request(), live=run, **extra, **context)
    assert _OPT_OUT not in when_finished, (
        f"{name}: a finished card carries the opt-out, so a click on the link "
        "it now shows would be silent"
    )


#: A page may answer a failed request itself, instead of leaving it to the
#: shared bar. The memory create form does: its banner names the status,
#: sits beside the fields and keeps what was typed, which is more use than
#: the bar. It then holds the bar back by attribute.
_ANSWERS_FOR_ITSELF = {"memory/_create_modal.html"}

#: The three failures that mean the request did not reach the page at all.
#: ``data-meho-error-bar="off"`` is blunt -- it silences the bar for every
#: one of them -- so a page that opts out has to answer all three, or a
#: kind it forgot is a kind nobody answers and the control goes dead again.
#: (``swapError`` and ``onLoadError`` are not on the list: these forms post
#: with ``hx-swap="none"``, so there is no swap to fail.)
_MUST_ANSWER = ("response-error", "send-error", "timeout")

#: Every spelling htmx accepts for an error handler in markup. The
#: camelCase names are what a script listens for; the hyphenated ones are
#: the ``hx-on::`` attribute form, and a scan for the first set alone walks
#: straight past the second.
_ERROR_HANDLER_SPELLINGS = (
    "responseError",
    "response-error",
    "sendError",
    "send-error",
    "swapError",
    "swap-error",
    "onLoadError",
    "load-error",
    "htmx:timeout",
    "htmx::timeout",
)


def test_no_page_answers_a_failed_request_without_cancelling_it() -> None:
    """One message per failure, not two.

    htmx accepts both ``hx-on::response-error`` and the camelCase event
    name, and a scan for one spelling walks past the other -- which is how
    the memory create form came to show its banner and the shared bar for
    the same 422.

    ``session-expiry.js`` is a separate, deliberate case and lives in the
    scripts rather than a template: it cancels at ``htmx:beforeOnLoad``,
    which stops htmx before any error event fires at all.
    """
    for path in _templates():
        name = path.relative_to(_TEMPLATES).as_posix()
        markup = _markup(path)
        handled = [s for s in _ERROR_HANDLER_SPELLINGS if s in markup]
        if not handled:
            continue
        assert name in _ANSWERS_FOR_ITSELF, (
            f"{name} answers a failed request itself ({', '.join(handled)}). "
            "Either leave it to the shared bar, or cancel the event so the "
            "operator is not told twice -- and say so here."
        )


@pytest.mark.parametrize("name", sorted(_ANSWERS_FOR_ITSELF))
def test_a_page_that_answers_for_itself_holds_the_bar_back_by_attribute(
    name: str,
) -> None:
    """And by the attribute, because cancelling the event cannot work here.

    htmx dispatches an error twice: the camelCase ``htmx:responseError``
    first, then a **separate** ``htmx:response-error`` object. An
    ``hx-on::`` attribute can only name the second -- HTML lowercases
    attribute names, so the camelCase spelling is not writable as an
    attribute at all -- and cancelling the second does nothing to the
    first, which the bar has already acted on.

    So a page that answers for itself opts out by attribute. That is read
    off the requesting element and needs no event.
    ``test_ui_error_bar_js`` proves the difference by running the real
    script against both dispatches.
    """
    markup = _markup(_TEMPLATES / name)
    form = re.search(r"<form\b[^>]*hx-on::response-error[^>]*>", markup, re.S)
    assert form, f"{name} no longer answers a failed request itself"
    assert _OPT_OUT in form.group(0), (
        f"{name} shows its own message for a failed request without holding "
        "the shared bar back, so the operator is told twice"
    )


@pytest.mark.parametrize("name", sorted(_ANSWERS_FOR_ITSELF))
def test_a_page_that_opts_out_answers_every_kind_of_failure(name: str) -> None:
    """A silenced bar plus an unhandled failure is a dead control again.

    The attribute silences the bar for every error event, not only the one
    the page happens to handle. A form that answers an HTTP error but not a
    dropped connection leaves the operator clicking Create into nothing --
    which is the failure this whole change exists to end, reintroduced in
    one element.
    """
    form = re.search(
        r"<form\b[^>]*" + re.escape(_OPT_OUT) + r"[^>]*>", _markup(_TEMPLATES / name), re.S
    )
    assert form, f"{name} no longer holds the bar back"
    missing = [kind for kind in _MUST_ANSWER if f"hx-on::{kind}=" not in form.group(0)]
    assert not missing, (
        f"{name} silences the shared bar but answers none of {missing} itself, "
        "so those failures now say nothing at all"
    )


@pytest.mark.parametrize("name", sorted(_ANSWERS_FOR_ITSELF))
def test_a_page_that_answers_for_itself_knows_who_asked(name: str) -> None:
    """Not every request from inside a form is the form being submitted.

    The memory body textarea posts a preview on every keystroke, from
    inside the form, so its failures bubble to the form's handlers. A
    handler that does not look at ``detail.elt`` reports a failed preview
    as a failed save and tells the operator to retry a submit they have
    not made.
    """
    markup = _markup(_TEMPLATES / name)
    assert re.search(r"detail\s*\?\s*event\.detail\.elt|detail\.elt", markup), (
        f"{name} answers every failure from inside itself the same way, so a "
        "failed preview reads as a failed save"
    )


@pytest.mark.parametrize("name", sorted(_ANSWERS_FOR_ITSELF))
def test_an_unconfirmed_write_is_not_reported_as_a_write_that_did_not_happen(
    name: str,
) -> None:
    """A lost connection after a save is not the same as no save.

    ``POST /ui/memory/create`` persists and *then* answers, so a send
    error or a timeout leaves the outcome genuinely unknown from the
    browser. Saying "No changes were saved" there is a claim the page
    cannot make, and acting on it -- a second Create with the slug left
    blank -- writes a second entry.
    """
    markup = _markup(_TEMPLATES / name)
    branch = re.search(r"kind === 'htmx:timeout'.*?\} else if \(status === 403\)", markup, re.S)
    assert branch, f"{name}: the send-error/timeout branch is gone"
    text = branch.group(0)
    assert "No changes were saved" not in text, (
        f"{name} claims nothing was saved for a failure whose outcome it "
        "cannot know; the save happens before the answer"
    )
    assert "may or may not" in text and "Check the memory list" in text, (
        f"{name} should say the outcome is unknown and point at the list"
    )


def test_no_opening_tag_holds_a_whitespace_eating_comment() -> None:
    """``{#-`` inside a tag glues the attribute above to the one below.

    It renders, it looks right in the source, and the result can be a
    single attribute with a made-up name. After a bare attribute it is
    silent and total: ``hidden`` plus ``{#- ... -#}`` plus
    ``data-meho-error-bar="off"`` became one attribute called
    ``hiddendata-meho-error-bar`` -- the element lost the opt-out *and*
    stopped being hidden, and the markup looked fine.

    After a quoted value a browser recovers and both attributes survive,
    so whether this bites depends on which attribute happens to come
    first. That is not a property to rely on: no opening tag carries one.
    """
    offenders = []
    for path in _templates():
        source = path.read_text(encoding="utf-8")
        for tag in re.findall(r"<[a-zA-Z][^<>]*?\{#.*?#\}[^<>]*?>", source, re.S):
            if "{#-" in tag or "-#}" in tag:
                offenders.append(path.relative_to(_TEMPLATES).as_posix())
    assert not offenders, (
        "a whitespace-eating Jinja comment sits inside an opening tag in "
        f"{sorted(set(offenders))}; move it above the tag, or drop the "
        "dashes so the whitespace survives"
    )


@pytest.mark.parametrize(
    ("name", "context"),
    [
        (
            "connectors/_credential_card.html",
            {"poll_url": "/x", "poll_seconds": 5},
        ),
    ],
)
def test_a_polling_span_renders_its_attributes_apart(name: str, context: dict[str, object]) -> None:
    """Rendered and parsed, not read off the source.

    The opt-out only works if a browser sees it as its own attribute. The
    source can look correct while the render glues it to its neighbour,
    so this asserts on what the parser ends up with.
    """
    from html.parser import HTMLParser

    source = (_TEMPLATES / name).read_text(encoding="utf-8")
    fragment = re.search(r"<span\b.*?</span>", source, re.S)
    assert fragment, f"{name} no longer holds the polling span"

    class _Follow:
        polling = True
        state = "waiting"

    html = get_jinja_env().from_string(fragment.group(0)).render(follow=_Follow(), **context)

    class _Collect(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.attrs: dict[str, str | None] = {}

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.attrs = dict(attrs)

    parser = _Collect()
    parser.feed(html)
    assert "hidden" in parser.attrs, f"{name}: the span is no longer hidden"
    assert parser.attrs.get("data-meho-error-bar") == "off", (
        f"{name}: the opt-out did not survive the render as its own attribute"
    )


def test_no_template_tries_to_silence_the_bar_by_cancelling() -> None:
    """A cancelled ``hx-on::`` error event never reaches the bar in time.

    It is the hyphenated event, dispatched second; the bar acted on the
    camelCase one before it. A template that relies on it looks right and
    does nothing, which is how this repo shipped two messages for one
    failure for the length of a commit.
    """
    for path in _templates():
        for handler in re.findall(r'hx-on::[a-z-]*error="([^"]*)"', _markup(path), re.S):
            assert "preventDefault" not in handler, (
                f"{path.name} cancels a hyphenated htmx error event to quiet the "
                'bar; that cannot work -- use data-meho-error-bar="off"'
            )


def test_a_swapped_in_error_body_also_clears_the_error_flag() -> None:
    """Eight forms swap their own 4xx body in. None may leave it an error.

    ``hx-on::before-swap`` with ``shouldSwap = true`` renders the server's
    validation message in place, which is the right answer for a form. But
    htmx still fires ``htmx:responseError`` unless the same handler sets
    ``isError = false`` -- and then the operator reads the field error and
    the shared bar at once. Every handler today clears it; this fails the
    day one does not.
    """
    offenders = []
    for path in _templates():
        markup = _markup(path)
        for handler in re.findall(r'hx-on::before-swap="([^"]*)"', markup, re.S):
            if "shouldSwap" in handler and "isError" not in handler:
                offenders.append(path.relative_to(_TEMPLATES).as_posix())
    assert not offenders, (
        "these swap a 4xx body in without clearing isError, so the shared bar "
        f"speaks over their own message: {sorted(set(offenders))}"
    )


def test_the_notices_box_itself_still_speaks() -> None:
    """The opt-out is on the poll's source, not on the box it swaps into.

    The notices appended there carry their own "View request" buttons. An
    opt-out on the box would reach them, and a failed click would open no
    modal and say nothing.
    """
    markup = _markup(_TEMPLATES / "base.html")
    box = re.search(r'<div\b[^>]*id="meho-run-notices"[^>]*>', markup, re.S)
    assert box, "the notices box is gone"
    assert _OPT_OUT not in box.group(0), "the notices box silences the buttons inside it"
    assert "meho-run-notices-poll" in _markup(_TEMPLATES / "base.html")


def test_the_notices_poll_asks_from_its_own_source() -> None:
    """The script has to use the opted-out span, or the split does nothing."""
    script = (_TEMPLATES.parent / "static" / "src" / "app" / "run-notices.js").read_text(
        encoding="utf-8"
    )
    assert "meho-run-notices-poll" in script
    assert re.search(r"source:\s*source", script), "the poll still asks from the box"
