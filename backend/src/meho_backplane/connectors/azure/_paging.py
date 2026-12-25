# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Reading every page of an Azure list, with limits.

Azure answers a list with ``value`` and, when more rows exist, a full URL in
``nextLink``. Resource Graph answers with ``data`` and a ``$skipToken``; the
next page is the same query with the token in ``options``. The helpers here
(:func:`list_all_pages`, :func:`query_resource_graph` and, for a read of
several queries, :func:`read_graph_pages`) follow those links until the list
ends or a limit stops them:

* :data:`MAX_PAGES` pages,
* :data:`MAX_SECONDS` seconds,
* :data:`MAX_ROWS` rows (the most rows one stored result holds).

When a limit stops a helper, the result says so: ``truncated`` is ``True``
and ``omission`` names the limit, how far the helper got, and how to narrow
the request. Resource Graph can also cut a result itself and give no token
for the next page (``resultTruncated``), or search only the first 10,000
subscriptions (``x-ms-tenant-subscription-limit-hit``); both are reported the
same way. When a later page of a Resource Graph query fails, the rows read
before it stay and the omission is ``page_failed``. Nothing is cut silently.

The result of :meth:`PagedRows.as_dict` keeps the rows under ``value`` and
the rest as plain values, so the dispatcher's result reduction recognises the
rows and keeps ``truncated`` and the omission next to the stored-result link.

Every ``nextLink`` is checked with
:func:`~meho_backplane.connectors.azure._http.check_azure_url` before the
token is sent to it, so a link to another host or another subscription, or
a link that is not a full https URL, fails the call and nothing is sent. A
list whose next page is outside the subscription (the subscription list)
names the exact path it allows (*link_paths*).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

import httpx

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.adapters.http import json_payload_or_empty
from meho_backplane.connectors.azure._errors import AzureApiError, AzureNotFoundError
from meho_backplane.connectors.azure._http import check_azure_url, send
from meho_backplane.connectors.azure._paths import RESOURCE_GRAPH_API_VERSION, RESOURCE_GRAPH_PATH
from meho_backplane.connectors.azure.session import AzureTargetLike

if TYPE_CHECKING:
    from meho_backplane.connectors.azure.connector import AzureConnector

__all__ = [
    "MAX_PAGES",
    "MAX_ROWS",
    "MAX_SECONDS",
    "SUBSCRIPTION_LIMIT_HEADER",
    "PageLimits",
    "PagedRows",
    "Pager",
    "list_all_pages",
    "query_resource_graph",
    "read_graph_pages",
]

#: Most pages one list reads.
MAX_PAGES: Final[int] = 50

#: Most seconds one list reads pages for.
MAX_SECONDS: Final[float] = 120.0

#: Most rows one list returns. The same as the most rows of a stored result.
MAX_ROWS: Final[int] = 10_000

#: Azure's answer header when it searched only the first 10,000 subscriptions.
SUBSCRIPTION_LIMIT_HEADER: Final[str] = "x-ms-tenant-subscription-limit-hit"

#: Errors after which a Resource Graph query keeps the rows it has. A login or
#: target error stops the whole read instead.
_PAGE_ERRORS: Final[tuple[type[Exception], ...]] = (
    AzureApiError,
    AzureNotFoundError,
    httpx.HTTPError,
)

#: Clock. Tests replace it to move time forward.
_monotonic = time.monotonic

_NARROW_HINT: Final[str] = (
    "Narrow the request if this operation has a parameter for it (for example a "
    "resource group, a filter, fewer subscriptions or a shorter time range) and ask "
    "again. If it has none, MEHO cannot read the rest of this list."
)

#: How the row limit is named in the omission: it is the stored-result cap.
_ROW_LIMIT_UNIT: Final[str] = "rows, the most one stored result holds"

_SUBSCRIPTION_LIMIT_MESSAGE: Final[str] = (
    "Azure searched only the first 10,000 subscriptions the login can see "
    f"({SUBSCRIPTION_LIMIT_HEADER}), so rows of the other subscriptions are missing. "
    "Name fewer subscriptions."
)

_GRAPH_CUT_MESSAGE: Final[str] = (
    "Azure Resource Graph cut the result and gave no token for the next page, "
    "so MEHO could not read more. Resource Graph does this when the query uses "
    "limit, sample or take, or when every output column is dynamic or null. "
    "Change the query so it has neither, or narrow it, and ask again."
)


@dataclass(frozen=True)
class PageLimits:
    """The limits of one list. The defaults are the module constants."""

    max_pages: int = MAX_PAGES
    max_seconds: float = MAX_SECONDS
    max_rows: int = MAX_ROWS


@dataclass
class PagedRows:
    """The rows of a list, and what was left out."""

    rows: list[Any] = field(default_factory=list)
    pages: int = 0
    truncated: bool = False
    #: Everything left out, in the order it happened.
    omissions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def omission(self) -> dict[str, Any] | None:
        """The first omission. Only a Resource Graph query can have more than one."""
        return self.omissions[0] if self.omissions else None

    def as_dict(self) -> dict[str, Any]:
        """The shape an operation returns.

        ``value`` holds the rows, like Azure's own answers. ``truncated``,
        ``omission`` (the messages of all omissions), ``omission_kind`` (the
        kind of the first one) and ``pages_read`` are plain values, so the
        result reduction keeps them inline when the rows go behind a
        stored-result link.
        """
        messages = [str(item["message"]) for item in self.omissions]
        return {
            "value": self.rows,
            "truncated": self.truncated,
            "omission": " ".join(messages) or None,
            "omission_kind": self.omission["kind"] if self.omission else None,
            "pages_read": self.pages,
        }


class Pager:
    """Counts pages, rows and time, and records what stopped the list.

    A read that cannot use the helpers of this module (the public price list,
    which gets no token) uses it directly, so it has the same limits.
    """

    def __init__(self, limits: PageLimits | None = None) -> None:
        self.limits = limits or PageLimits()
        self.result = PagedRows()
        #: Why the read stopped at a limit; ``None`` while it may go on.
        self.stopped: str | None = None
        #: The first error of a page that failed.
        self.first_error: Exception | None = None
        self._started = _monotonic()

    def add(self, rows: object) -> bool:
        """Add one page. Returns ``False`` when the row limit was reached."""
        self.result.pages += 1
        page = rows if isinstance(rows, list) else []
        room = self.limits.max_rows - len(self.result.rows)
        self.result.rows.extend(page[:room])
        if len(page) > room:
            self._stop("row_limit", self.limits.max_rows, _ROW_LIMIT_UNIT)
            return False
        return True

    def may_read_more(self) -> bool:
        """Check the page, row and time limits before the next page."""
        if self.stopped is not None:
            return False
        if len(self.result.rows) >= self.limits.max_rows:
            self._stop("row_limit", self.limits.max_rows, _ROW_LIMIT_UNIT)
            return False
        if self.result.pages >= self.limits.max_pages:
            self._stop("page_limit", self.limits.max_pages, "pages")
            return False
        if _monotonic() - self._started >= self.limits.max_seconds:
            self._stop("time_limit", self.limits.max_seconds, "seconds")
            return False
        return True

    def note_resource_graph_cut(self, answer: dict[str, Any], received: int) -> None:
        """Record it when Resource Graph says the result is cut and gives no token.

        ``resultTruncated`` is the string ``"true"`` then. When the answer
        also says how many rows match (``totalRecords``) and the query
        *received* every one of them, nothing is missing and nothing is
        recorded.
        """
        if str(answer.get("resultTruncated")).lower() != "true":
            return
        total = answer.get("totalRecords")
        if isinstance(total, int) and not isinstance(total, bool):
            if received >= total:
                return
        else:
            total = None
        self._record("result_truncated", _GRAPH_CUT_MESSAGE, limit=None, total_records=total)

    def note_subscription_limit(self, response: httpx.Response) -> None:
        """Record it once when Azure searched only the first 10,000 subscriptions."""
        hit = response.headers.get(SUBSCRIPTION_LIMIT_HEADER, "").strip().lower() == "true"
        if hit and all(item["kind"] != "subscription_limit" for item in self.result.omissions):
            self._record("subscription_limit", _SUBSCRIPTION_LIMIT_MESSAGE)

    def note_page_failed(self, exc: Exception, page: int, subscriptions: int) -> str:
        """Record that *page* of a query failed. Returns the reason in one sentence.

        The text holds Azure's cleaned error, or only the class of a lost
        connection.
        """
        if self.first_error is None:
            self.first_error = exc
        detail = (
            str(exc)
            if isinstance(exc, AzureApiError | AzureNotFoundError)
            else f"the connection to Azure failed ({type(exc).__name__})"
        )
        reason = f"Page {page} of the query failed: {detail}"
        self._record(
            "page_failed",
            f"{reason} Rows of these {subscriptions} subscriptions from that page on are "
            "missing; rows read before are kept.",
            page=page,
            subscription_count=subscriptions,
        )
        return reason

    def _stop(self, kind: str, limit: float, unit: str) -> None:
        self.stopped = f"MEHO stopped at its limit of {limit:g} {unit}."
        message = f"{self.stopped} Azure has more rows that are not in this result. {_NARROW_HINT}"
        self._record(kind, message, limit=limit)

    def _record(self, kind: str, message: str, **details: Any) -> None:
        self.result.truncated = True
        self.result.omissions.append(
            {
                "kind": kind,
                "pages_read": self.result.pages,
                "rows_returned": len(self.result.rows),
                "message": message,
                **details,
            }
        )


def _value_page(body: dict[str, Any]) -> tuple[object, object]:
    """The rows and the next link of a usual Azure list page."""
    return body.get("value"), body.get("nextLink")


async def list_all_pages(
    connector: AzureConnector,
    target: AzureTargetLike,
    path: str,
    *,
    operator: Operator,
    api_version: str,
    params: dict[str, Any] | None = None,
    limits: PageLimits | None = None,
    body: dict[str, Any] | None = None,
    read_page: Callable[[dict[str, Any]], tuple[object, object]] = _value_page,
    link_hosts: Iterable[str] = (),
    link_paths: Iterable[str] = (),
) -> PagedRows:
    """Read *path* and follow its next links until the list ends or a limit stops it.

    *path* is a hand-written path on the target's Resource Manager host. With
    *body* every page is a POST of that body; only a read may use it, because
    the call is sent again after a 5xx or a lost connection. *read_page*
    returns the rows and the next link of one answer (the default reads
    ``value`` and ``nextLink``).

    Every next link must be a full URL from Azure inside the target's
    subscription, or point to exactly one of *link_paths* on the same host,
    or to one of *link_hosts*. The target's token goes there too, so name
    only what this list needs. Any other link (another host, another
    subscription, a relative path) fails the call before a request is made.
    The link already holds the ``api-version`` and the page token, so it is
    sent as it is. Only a list with *link_paths* (the subscription list) adds
    its ``api-version`` to a link that has none.
    """
    hosts, paths = tuple(link_hosts), tuple(link_paths)
    pager = Pager(limits)
    method = "GET" if body is None else "POST"
    url = path
    query: dict[str, Any] | None = {**(params or {}), "api-version": api_version}
    while True:
        response = await send(
            connector,
            target,
            method,
            url,
            operator=operator,
            params=query,
            json=body,
            repeatable=True,
            extra_hosts=hosts,
            extra_paths=paths,
        )
        rows, link = read_page(json_payload_or_empty(response))
        if not pager.add(rows) or not isinstance(link, str) or not link:
            return pager.result
        checked = check_azure_url(target, link, extra_hosts=hosts, extra_paths=paths)
        if not pager.may_read_more():
            return pager.result
        if paths and "api-version" not in checked.params:
            link = str(checked.copy_set_param("api-version", api_version))
        url, query = link, None


async def read_graph_pages(
    connector: AzureConnector,
    target: AzureTargetLike,
    query: dict[str, Any],
    pager: Pager,
    *,
    operator: Operator,
    keep: Callable[[object], bool] | None = None,
) -> str | None:
    """Run one Resource Graph query into *pager* and follow ``$skipToken``.

    *query* is the request body (``query``, ``subscriptions``, ``options``).
    The query is a read, so it is repeated after a 5xx or a lost connection
    like a GET, and it is paced to Resource Graph's limit per login. A row
    that *keep* refuses is dropped. Several queries can share one *pager*, and
    so one set of limits.

    Returns ``None`` when the query was read to its end, else why not: a page
    failed (its error is ``pager.first_error`` when it is the first one) or a
    limit stopped the read. The omission says the same.
    """
    subscriptions = query.get("subscriptions")
    count = len(subscriptions) if isinstance(subscriptions, list) else 0
    given = query.get("options")
    options: dict[str, Any] = given if isinstance(given, dict) else {}
    body = query
    page = received = 0
    while pager.may_read_more():
        page += 1
        try:
            response = await send(
                connector,
                target,
                "POST",
                RESOURCE_GRAPH_PATH,
                operator=operator,
                params={"api-version": RESOURCE_GRAPH_API_VERSION},
                json=body,
                repeatable=True,
                resource_graph=True,
            )
        except _PAGE_ERRORS as exc:
            return pager.note_page_failed(exc, page, count)
        pager.note_subscription_limit(response)
        answer = json_payload_or_empty(response)
        data = answer.get("data")
        rows = data if isinstance(data, list) else []
        received += len(rows)
        if not pager.add(rows if keep is None else [row for row in rows if keep(row)]):
            break
        token = answer.get("$skipToken")
        if not isinstance(token, str) or not token:
            pager.note_resource_graph_cut(answer, received)
            return None
        body = {**query, "options": {**options, "$skipToken": token}}
    return pager.stopped


async def query_resource_graph(
    connector: AzureConnector,
    target: AzureTargetLike,
    query: dict[str, Any],
    *,
    operator: Operator,
    limits: PageLimits | None = None,
) -> PagedRows:
    """Run one Resource Graph query (:func:`read_graph_pages`) and return its rows.

    When a page fails, the rows read before it stay and the result says so
    (``omission_kind`` is ``page_failed``). When no row was read before it,
    the error is raised, so a failure never looks like an empty list.
    """
    pager = Pager(limits)
    await read_graph_pages(connector, target, query, pager, operator=operator)
    if pager.first_error is not None and not pager.result.rows:
        raise pager.first_error
    return pager.result
