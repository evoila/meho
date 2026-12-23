# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The answer fields of the GitHub operations that hold text somebody else wrote.

Anyone who may open an issue or a pull request in a repository, on a public
one everybody, can write its title, its text and a comment. An agent gets
these values in the vendor envelope
(:mod:`meho_backplane.operations.untrusted_fields`).

Numbers, node ids, SHAs, links, logins, label names and branch names stay
plain: a later call needs them.

The ingested operations have the op id ``<METHOD>:<path>`` of GitHub's own
API description, so their names are listed here and not next to a handler.
An edit (``PATCH``) or sub-issue link (``POST`` / ``DELETE``) is listed too:
it answers with the whole issue or pull request, not only with the part the
caller sent.
"""

from __future__ import annotations

from typing import Final

from meho_backplane.operations import register_untrusted_text_fields

__all__ = ["INGESTED_TEXT_FIELDS", "INGESTED_TEXT_OPS"]

_REPO: Final = "/repos/{owner}/{repo}"
_ISSUE: Final = f"{_REPO}/issues/{{issue_number}}"
_PULL: Final = f"{_REPO}/pulls/{{pull_number}}"
_REVIEW: Final = f"{_PULL}/reviews/{{review_id}}"

#: The free-text fields of an issue, a pull request, a review and a comment.
#: ``description`` is that of a label, a milestone or a repository inside
#: them. ``rename`` holds the old and the new title in a timeline.
INGESTED_TEXT_FIELDS: Final[tuple[str, ...]] = (
    "title",
    "body",
    "body_text",
    "body_html",
    "description",
    "diff_hunk",
    "commit_title",
    "commit_message",
    "message",
    "dismissal_message",
    "rename",
)

#: The ingested operations that answer with issues, pull requests, reviews or comments.
INGESTED_TEXT_OPS: Final[tuple[str, ...]] = (
    "GET:/issues",
    "GET:/user/issues",
    "GET:/orgs/{org}/issues",
    "GET:/search/issues",
    f"GET:{_REPO}/issues",
    f"GET:{_REPO}/issues/comments",
    f"GET:{_REPO}/issues/comments/{{comment_id}}",
    f"GET:{_REPO}/issues/events",
    f"GET:{_REPO}/issues/events/{{event_id}}",
    f"GET:{_ISSUE}",
    f"GET:{_ISSUE}/comments",
    f"GET:{_ISSUE}/dependencies/blocked_by",
    f"GET:{_ISSUE}/dependencies/blocking",
    f"GET:{_ISSUE}/events",
    f"GET:{_ISSUE}/parent",
    f"GET:{_ISSUE}/sub_issues",
    f"POST:{_ISSUE}/sub_issues",
    f"DELETE:{_ISSUE}/sub_issue",
    f"GET:{_ISSUE}/timeline",
    f"PATCH:{_ISSUE}",
    f"GET:{_REPO}/pulls",
    f"GET:{_REPO}/pulls/comments",
    f"GET:{_REPO}/pulls/comments/{{comment_id}}",
    f"GET:{_PULL}",
    f"GET:{_PULL}/comments",
    f"GET:{_PULL}/reviews",
    f"GET:{_REVIEW}",
    f"GET:{_REVIEW}/comments",
    f"PATCH:{_PULL}",
    f"GET:{_REPO}/comments",
    f"GET:{_REPO}/comments/{{comment_id}}",
    f"GET:{_REPO}/commits/{{commit_sha}}/comments",
    f"GET:{_REPO}/commits/{{commit_sha}}/pulls",
)

for _op_id in INGESTED_TEXT_OPS:
    register_untrusted_text_fields(_op_id, INGESTED_TEXT_FIELDS)

register_untrusted_text_fields("gh.composite.issue_search", ("title",))
register_untrusted_text_fields("gh.composite.issue_view", ("title", "body"))
register_untrusted_text_fields("gh.composite.project_view", ("title",))
# It passes the pull request, its checks and its reviews on as GitHub sent
# them. ``summary`` and ``text`` are the output a check run wrote.
register_untrusted_text_fields(
    "gh.composite.pr_status_summary", (*INGESTED_TEXT_FIELDS, "summary", "text")
)
# Both return GitHub's verbatim parent issue under ``parent``.
for _op_id in ("gh.composite.sub_issue_add", "gh.composite.sub_issue_move"):
    register_untrusted_text_fields(_op_id, INGESTED_TEXT_FIELDS)
