# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``k8s.apply`` with ``take_over_kubectl_apply``: replace what ``kubectl apply`` set.

The apply of one document then has two steps, as in
``kubectl apply --server-side``:

1. Move the fields that ``kubectl apply`` owns to MEHO
   (:mod:`~meho_backplane.connectors.kubernetes._kubectl_takeover`). This
   changes only ``metadata.managedFields``. The patch names the state it was
   made for; when the object changed in between, MEHO reads it again.
2. Apply the manifest. The API server now removes each moved field that the
   manifest leaves out and that nobody else owns.

A dry run stores nothing, so step 2 cannot see step 1. The dry run
therefore asks the API server three things, all with ``dryRun=All``: does
it accept the move, does the apply conflict with a third tool, and does it
accept the final object that MEHO worked out.

The real run asks the last of these before it moves anything. So a refused
object changes nothing, and MEHO knows which fields the apply will remove.
In an approved run it compares them with the approval card
(:func:`_check_approved`): an old owner or a removed field that the card
does not show stops the call before the move.

The answer names the managers the fields come from
(``ownership_moved_from``) and the fields that lose their value
(``removes``). It never holds a value.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any, Final

from kubernetes_asyncio.dynamic import DynamicClient

from meho_backplane.connectors.kubernetes._kubectl_takeover import (
    TakeoverError,
    TakeoverPlan,
    final_object,
    lost_fields,
    merge_patch,
    ownership_patch,
    plan_takeover,
)
from meho_backplane.connectors.kubernetes.ops_write_apply_summary import _shown_manager
from meho_backplane.connectors.kubernetes.ops_write_dangerous import (
    FIELD_MANAGER,
    _field_conflicts,
    _reject,
    _send_apply,
    _shown_conflicts,
    error_subject,
)
from meho_backplane.operations._preview import approved_preview
from meho_backplane.redaction import get_default_policy, redact
from meho_backplane.redaction.secret_text import hide_secret_text_leaves

__all__ = ["apply_with_takeover"]

#: How often MEHO reads the object again when it changed during the move.
_MOVE_ATTEMPTS: Final[int] = 5

#: Most removed fields of one object. All of them must fit on the approval card.
_MAX_REMOVED: Final[int] = 200

_OP_ID: Final[str] = "k8s.apply"
_MOVE: Final[str] = "move of the kubectl apply fields"
_MOVED_NOTE: Final[str] = (
    " The fields of kubectl apply already belong to MEHO now; no value of the object "
    "was changed. The same call can run again."
)


def _ok(response: Any) -> bool:
    return bool(200 <= response.status <= 299)


def _parsed(body: str, subject: str) -> dict[str, Any]:
    """The object in an answer; anything else is an error, never an empty object."""
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        parsed = None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("metadata"), dict):
        raise TakeoverError(f"the API server's answer for {subject} is not an object")
    return parsed


async def _plan(dyn: DynamicClient, resource: Any, doc: dict[str, Any]) -> TakeoverPlan | None:
    """Read the live object and plan the move. ``None``: nothing to move, or no object yet."""
    metadata = doc.get("metadata") or {}
    subject = error_subject(doc)
    response = await dyn.get(
        resource, name=metadata.get("name"), namespace=metadata.get("namespace"), serialize=False
    )
    body = await response.text()
    if response.status == 404:
        return None
    if not _ok(response):
        raise _reject(response, body, subject, force_conflicts=False, action="read")
    return plan_takeover(_parsed(body, subject), field_manager=FIELD_MANAGER, subject=subject)


async def _patch(
    dyn: DynamicClient, resource: Any, doc: dict[str, Any], patch: dict[str, Any], *, dry_run: bool
) -> tuple[Any, str]:
    """Send one JSON merge patch; return the raw response and its text."""
    metadata = doc["metadata"]
    response = await dyn.patch(
        resource,
        body=patch,
        name=metadata.get("name"),
        namespace=metadata.get("namespace"),
        content_type="application/merge-patch+json",
        field_manager=FIELD_MANAGER,
        serialize=False,
        **({"dry_run": "All"} if dry_run else {}),
    )
    return response, await response.text()


def _facts(plan: TakeoverPlan, removes: list[str], subject: str) -> dict[str, Any]:
    """The names of the answer. Each is text of the cluster, so each is checked first."""
    if len(removes) > _MAX_REMOVED:
        raise TakeoverError(
            f"the manifest leaves out {len(removes)} fields that {subject} has. MEHO removes "
            f"at most {_MAX_REMOVED} in one call. Check that the manifest is complete."
        )
    policy = get_default_policy()
    return {
        "ownership_moved_from": [_shown_manager(name) for name in plan.moved_from],
        "removes": [str(redact(path, policy).redacted) for path in removes],
    }


async def _check_final(
    dyn: DynamicClient, resource: Any, doc: dict[str, Any], plan: TakeoverPlan
) -> tuple[Any, str, dict[str, Any] | None]:
    """Ask the API server for a dry run of the final object. Stores nothing.

    Returns the answer and the facts; the facts are ``None`` for a refusal.
    """
    subject = error_subject(doc)
    final, gone = final_object(plan, doc)
    response, body = await _patch(dyn, resource, doc, merge_patch(plan.live, final), dry_run=True)
    if not _ok(response):
        return response, body, None
    removes = lost_fields(plan.live, _parsed(body, subject), gone)
    return response, body, _facts(plan, removes, subject)


def _place_of(entry: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(entry.get(key) for key in ("api_version", "kind", "namespace", "name"))


def _check_approved(doc: dict[str, Any], facts: dict[str, Any]) -> None:
    """Stop an approved run that would take or remove more than its card shows.

    Does nothing when no approval card belongs to this run. The live texts
    get the same hiding as the card before the two are compared. Texts that
    look the same are counted, so one more removed list value is seen too.
    """
    card = approved_preview(_OP_ID)
    if card is None:
        return
    metadata = doc.get("metadata") or {}
    live = hide_secret_text_leaves(
        {
            "api_version": doc.get("apiVersion"),
            "kind": doc.get("kind"),
            "namespace": metadata.get("namespace"),
            "name": metadata.get("name"),
            **facts,
        }
    )
    applied = card.get("applied")
    entries = applied if isinstance(applied, list) else []
    shown = next(
        (e for e in entries if isinstance(e, dict) and _place_of(e) == _place_of(live)), None
    )
    subject = error_subject(doc)
    if shown is None:
        raise TakeoverError(
            f"the approval card does not show what the takeover of {subject} removes, so "
            "the object was not changed. Send a new request."
        )
    for key in ("ownership_moved_from", "removes"):
        approved = shown.get(key)
        known = Counter(map(str, approved)) if isinstance(approved, list) else Counter()
        if Counter(live[key]) - known:
            raise TakeoverError(
                f"{subject} changed after the approval: kubectl apply now owns more of it than "
                "the approval card shows. The object was not changed. Send a new request."
            )


async def _dry_run(
    dyn: DynamicClient,
    resource: Any,
    doc: dict[str, Any],
    plan: TakeoverPlan,
    *,
    force_conflicts: bool,
) -> tuple[Any, str, dict[str, Any]]:
    """Check the move, the conflicts and the final object. Stores nothing."""
    subject = error_subject(doc)
    response, body = await _patch(dyn, resource, doc, ownership_patch(plan), dry_run=True)
    if not _ok(response):
        raise _reject(response, body, subject, force_conflicts=force_conflicts, action=_MOVE)

    # Before the move this can fail in ways the real apply will not: a
    # conflict with kubectl apply, or an invalid mix of old and new (422).
    response, body = await _send_apply(dyn, resource, doc, dry_run=True, force_conflicts=False)
    conflicts = _field_conflicts(body) if response.status == 409 else []
    # A manager that also keeps fields of its own can still be in conflict.
    settled = set(plan.moved_from) - plan.stay
    third = [pair for pair in conflicts if pair["owner"] not in settled]
    if not _ok(response) and not conflicts and response.status != 422:
        raise _reject(response, body, subject, force_conflicts=force_conflicts)
    if third and not force_conflicts:
        raise _reject(response, body, subject, force_conflicts=False, conflicts=third)

    response, body, facts = await _check_final(dyn, resource, doc, plan)
    if facts is None:
        raise _reject(response, body, subject, force_conflicts=force_conflicts)
    if force_conflicts:
        facts["takes_over"] = _shown_conflicts(third)
    return response, body, facts


async def _move(dyn: DynamicClient, resource: Any, doc: dict[str, Any]) -> dict[str, Any] | None:
    """Check the final object and the approval, then store the move; return the facts.

    Reads the object again when it changed since the last read (HTTP 409).
    Every new read is checked against the approval again. ``None``: nothing
    to move.
    """
    for attempt in range(1, _MOVE_ATTEMPTS + 1):
        plan = await _plan(dyn, resource, doc)
        if plan is None:
            return None
        action = "server-side apply"
        response, body, facts = await _check_final(dyn, resource, doc, plan)
        if facts is not None:
            _check_approved(doc, facts)
            action = _MOVE
            response, body = await _patch(dyn, resource, doc, ownership_patch(plan), dry_run=False)
            if _ok(response):
                return facts
        if response.status != 409 or attempt == _MOVE_ATTEMPTS:
            raise _reject(response, body, error_subject(doc), force_conflicts=False, action=action)
    return None


async def apply_with_takeover(
    dyn: DynamicClient,
    resource: Any,
    doc: dict[str, Any],
    *,
    dry_run: bool,
    force_conflicts: bool,
) -> tuple[Any, str, dict[str, Any]] | None:
    """Take *doc*'s object over from ``kubectl apply`` and apply it.

    Returns the API server's answer (always 2xx) and the facts for the
    result. Returns ``None`` when there is nothing to take over: the caller
    then runs the normal apply. Raises for every refused step.
    """
    if resource.namespaced and not (doc.get("metadata") or {}).get("namespace"):
        return None  # The normal apply says that the namespace is missing.
    if dry_run:
        plan = await _plan(dyn, resource, doc)
        if plan is None:
            return None
        return await _dry_run(dyn, resource, doc, plan, force_conflicts=force_conflicts)
    facts = await _move(dyn, resource, doc)
    if facts is None:
        return None
    subject = error_subject(doc)
    response, body = await _send_apply(
        dyn, resource, doc, dry_run=False, force_conflicts=force_conflicts
    )
    if not _ok(response):
        raise _reject(response, body, subject, force_conflicts=force_conflicts, note=_MOVED_NOTE)
    return response, body, facts
