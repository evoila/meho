# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Work out what it means to take an object over from ``kubectl apply``.

A server-side apply removes only the fields that its own manager set
before. When ``kubectl apply`` made the object, its fields belong to the
manager ``kubectl-client-side-apply``. MEHO then cannot remove one, for
example the ``emptyDir`` of a volume that becomes a claim: the API server
keeps both and answers HTTP 422.

``kubectl apply --server-side`` solves this for itself: it moves the fields
of the client-side apply to the server-side one in ``metadata.managedFields``
(``UpgradeManagedFields`` in ``k8s.io/client-go/util/csaupgrade``). This
module makes the same plan for the manager ``meho``. It sends nothing.

* :func:`plan_takeover` reads ``managedFields`` of the live object and gives
  the new list. A manager counts as ``kubectl apply`` when it has that name,
  or when it owns the last-applied annotation, as ``kubectl`` itself decides.
* :func:`final_object` gives the object as it would be after the apply, so
  the API server can check it in one dry run. It also lists the fields that
  the apply removes. The live ``managedFields`` say how each list is merged,
  so no schema is needed.
* :func:`lost_fields` keeps the removed fields whose value is really gone.
  An entry of a value list shows as ``[value]``: its key is the value itself.
* :func:`merge_patch` gives the patch between two objects. It always holds
  ``apiVersion`` and ``kind``: the trace hides the values of a Secret by its
  ``kind``.

The ownership records come from the cluster, so every one is checked before
MEHO works with it (:func:`_check_fields`). A record MEHO cannot read, or an
object without a ``resourceVersion``, is an error before the first patch.

Field format: https://kubernetes.io/docs/reference/using-api/server-side-apply/
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any, Final

__all__ = [
    "KUBECTL_MANAGER",
    "TakeoverError",
    "TakeoverPlan",
    "final_object",
    "lost_fields",
    "merge_patch",
    "ownership_patch",
    "plan_takeover",
]

#: The manager name that ``kubectl apply`` records.
KUBECTL_MANAGER: Final[str] = "kubectl-client-side-apply"

_LAST_APPLIED_KEY: Final[str] = "f:kubectl.kubernetes.io/last-applied-configuration"
_MISSING: Final[Any] = object()

#: The one key of a Kubernetes list entry that a manifest may leave out.
_KEY_DEFAULTS: Final[dict[str, str]] = {"protocol": "TCP"}

#: Deepest ``fieldsV1`` tree MEHO reads. Real objects stay far below it.
_MAX_DEPTH: Final[int] = 64

#: Shown for an entry of a value list. Its key in ``fieldsV1`` is the value itself.
_VALUE_NOT_SHOWN: Final[str] = "[value]"

#: The parts of ``metadata`` that a manifest sets. The others are the server's.
_METADATA_PARTS: Final[tuple[str, ...]] = (
    "labels",
    "annotations",
    "finalizers",
    "ownerReferences",
)


class TakeoverError(ValueError):
    """The fields of ``kubectl apply`` cannot be moved to MEHO. Nothing was changed."""


@dataclass(frozen=True)
class TakeoverPlan:
    """The move of one object's fields from ``kubectl apply`` to MEHO.

    ``moved_from`` names the managers. ``moved`` is every field MEHO owns
    after the move, ``others`` every field that someone else owns, and
    ``stay`` names the managers of ``others``. A manager can be in both
    lists: only its ``kubectl apply`` part moves.
    """

    live: dict[str, Any]
    managed_fields: list[dict[str, Any]]
    moved_from: tuple[str, ...]
    moved: dict[str, Any]
    others: dict[str, Any]
    stay: frozenset[str]


def _union(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """All fields of two ``fieldsV1`` trees."""
    out = dict(left)
    for key, below in right.items():
        out[key] = _union(out[key], below) if key in out else below
    return out


def _is_field_key(key: str) -> bool:
    """True for a key that the ``fieldsV1`` format defines."""
    kind, colon, rest = key.partition(":")
    if key == "." or (kind == "f" and colon):
        return True
    if kind not in ("k", "v", "i") or not colon:
        return False
    try:
        value = json.loads(rest)
    except (ValueError, RecursionError):
        return False
    if kind == "k":
        return isinstance(value, dict) and bool(value)
    if kind == "i":
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return True


def _check_fields(fields: Any) -> bool:
    """True when *fields* is a ``fieldsV1`` tree that MEHO can read to its end."""
    left = [(fields, 1)]
    while left:
        node, depth = left.pop()
        if not isinstance(node, dict) or depth > _MAX_DEPTH:
            return False
        if not all(_is_field_key(key) for key in node):
            return False
        left.extend((below, depth + 1) for below in node.values())
    return True


def _entries(live: dict[str, Any], subject: str) -> list[dict[str, Any]]:
    """The ``managedFields`` of *live*; an entry MEHO cannot read is an error."""
    entries = (live.get("metadata") or {}).get("managedFields") or []
    if not isinstance(entries, list) or not all(
        isinstance(entry, dict) and _check_fields(entry.get("fieldsV1", {})) for entry in entries
    ):
        raise TakeoverError(f"MEHO cannot read who owns the fields of {subject}")
    return entries


def _is_client_side_apply(entry: dict[str, Any]) -> bool:
    """True for the entry of a client-side ``kubectl apply``."""
    if entry.get("operation") != "Update" or entry.get("subresource"):
        return False
    if entry.get("manager") == KUBECTL_MANAGER:
        return True
    metadata = entry.get("fieldsV1", {}).get("f:metadata") or {}
    return _LAST_APPLIED_KEY in (metadata.get("f:annotations") or {})


def plan_takeover(live: dict[str, Any], *, field_manager: str, subject: str) -> TakeoverPlan | None:
    """The plan for *live*, or ``None`` when ``kubectl apply`` owns nothing of it.

    Raises :class:`TakeoverError` when the entries to join are recorded
    under another API version than the manifest: their paths can differ, so
    joining them could leave a field that nobody removes. Raises it too for
    an object without a ``resourceVersion``: the API server would then not
    check that the patch was made for the state it changes.
    """
    entries = _entries(live, subject)
    old = [entry for entry in entries if _is_client_side_apply(entry)]
    if not old:
        return None
    version = live["metadata"].get("resourceVersion")
    if not isinstance(version, str) or not version:
        raise TakeoverError(f"the API server gave {subject} without a resourceVersion")
    own = [
        entry
        for entry in entries
        if entry.get("manager") == field_manager
        and entry.get("operation") == "Apply"
        and not entry.get("subresource")
    ]
    other_versions = sorted(
        {str(entry.get("apiVersion")) for entry in [*old, *own]} - {str(live.get("apiVersion"))}
    )
    if other_versions:
        raise TakeoverError(
            f"the fields of {subject} are recorded under {', '.join(other_versions)}. "
            "Write the manifest with that apiVersion to take the object over."
        )
    joined: dict[str, Any] = {}
    for entry in [*own, *old]:
        joined = _union(joined, entry.get("fieldsV1", {}))
    rest = [entry for entry in entries if entry not in old and entry not in own]
    others: dict[str, Any] = {}
    for entry in rest:
        others = _union(others, entry.get("fieldsV1", {}))
    new_entry = {
        **(own or old)[0],
        "manager": field_manager,
        "operation": "Apply",
        "fieldsV1": joined,
    }
    return TakeoverPlan(
        live=live,
        managed_fields=[new_entry, *rest],
        moved_from=tuple(dict.fromkeys(str(entry.get("manager")) for entry in old)),
        moved=joined,
        others=others,
        stay=frozenset(str(entry.get("manager")) for entry in rest if not entry.get("subresource")),
    )


def _identity(live: dict[str, Any]) -> dict[str, Any]:
    """The head of a patch: a patch of an older state is a conflict (HTTP 409)."""
    return {
        "apiVersion": live.get("apiVersion"),
        "kind": live.get("kind"),
        "metadata": {"resourceVersion": live["metadata"]["resourceVersion"]},
    }


def ownership_patch(plan: TakeoverPlan) -> dict[str, Any]:
    """The merge patch that moves the fields. It changes no value of the object."""
    patch = _identity(plan.live)
    patch["metadata"]["managedFields"] = plan.managed_fields
    return patch


def _entry_matches(item: Any, keys: dict[str, Any]) -> bool:
    return isinstance(item, dict) and all(
        item.get(name, _KEY_DEFAULTS.get(name)) == value for name, value in keys.items()
    )


def _place(value: Any, key: str) -> Any:
    """The dict key or list index that the field *key* names in *value*, or ``_MISSING``."""
    kind, _, rest = key.partition(":")
    if kind == "f":
        return rest if isinstance(value, dict) and rest in value else _MISSING
    if not isinstance(value, list):
        return _MISSING
    wanted = json.loads(rest)
    if kind == "k":
        found = (i for i, item in enumerate(value) if _entry_matches(item, wanted))
        return next(found, _MISSING)
    if kind == "v":
        return next((i for i, item in enumerate(value) if item == wanted), _MISSING)
    return wanted if kind == "i" and 0 <= wanted < len(value) else _MISSING


def _child(value: Any, key: str) -> Any:
    place = _place(value, key)
    return _MISSING if place is _MISSING else value[place]


def _single_fields(path: tuple[str, ...], below: dict[str, Any]) -> list[tuple[str, ...]]:
    """*path*, or each field below it. A list entry stays one field."""
    names = [key for key in below if key.startswith("f:")]
    if not names or path[-1].startswith("k:"):
        return [path]
    return [one for key in names for one in _single_fields((*path, key), below[key])]


def _last_index_first(key: str) -> int:
    """Sort key: entries named by their place go from the last one to the first.

    Taking one out moves only the entries behind it.
    """
    return -int(key[2:]) if key.startswith("i:") else 0


def _remove(
    obj: Any,
    manifest: Any,
    moved: dict[str, Any],
    others: dict[str, Any],
    path: tuple[str, ...],
    gone: list[tuple[str, ...]],
) -> None:
    """Take each field of *moved* out of *obj* that the manifest and all others leave out.

    The fields that name a list entry stay as long as the entry does.
    """
    names = json.loads(path[-1][2:]) if path and path[-1].startswith("k:") else {}
    for key in sorted(moved, key=_last_index_first):
        below = moved[key]
        place = _MISSING if key == "." or key[2:] in names else _place(obj, key)
        if place is _MISSING:
            continue
        wanted = _child(manifest, key)
        if wanted is _MISSING and key not in others:
            del obj[place]
            gone.extend(_single_fields((*path, key), below))
        else:
            _remove(obj[place], wanted, below, others.get(key) or {}, (*path, key), gone)


def _overlay(old: Any, new: Any, owned: dict[str, Any]) -> Any:
    """*new* written over *old*. *owned* says how: a field with nothing below is one value."""
    if isinstance(old, dict) and isinstance(new, dict) and (owned or not old):
        out = dict(old)
        for name, value in new.items():
            out[name] = (
                _overlay(old[name], value, owned.get(f"f:{name}") or {}) if name in old else value
            )
        return out
    if not (isinstance(old, list) and isinstance(new, list)):
        return new
    if any(key.startswith("v:") for key in owned):
        return [*new, *(item for item in old if item not in new)]
    keyed = [json.loads(key[2:]) for key in owned if key.startswith("k:")]
    if not keyed:
        return new
    names = list(keyed[0])
    left = list(old)
    joined = []
    for item in new:
        keys = {n: item.get(n, _KEY_DEFAULTS.get(n)) for n in names} if _is_map(item) else {}
        match = next((x for x in left if keys and _entry_matches(x, keys)), None)
        if match is None:
            joined.append(item)
            continue
        left.remove(match)
        below: dict[str, Any] = next(
            (owned[k] for k in owned if k[:2] == "k:" and json.loads(k[2:]) == keys), {}
        )
        joined.append(_overlay(match, item, below))
    return [*joined, *left]


def _is_map(value: Any) -> bool:
    return isinstance(value, dict)


def final_object(
    plan: TakeoverPlan, manifest: dict[str, Any]
) -> tuple[dict[str, Any], list[tuple[str, ...]]]:
    """The object after the move and the apply, and the fields that the apply removes."""
    final = copy.deepcopy(plan.live)
    gone: list[tuple[str, ...]] = []
    _remove(final, manifest, plan.moved, plan.others, (), gone)
    owned = _union(plan.moved, plan.others)
    for name, value in manifest.items():
        if name in ("apiVersion", "kind", "status"):
            continue
        below = owned.get(f"f:{name}") or {}
        if name != "metadata":
            final[name] = _overlay(final[name], value, below) if name in final else value
            continue
        for part in _METADATA_PARTS:
            if value.get(part) is not None:
                old = final["metadata"].get(part)
                new = value[part]
                final["metadata"][part] = (
                    new if old is None else _overlay(old, new, below.get(f"f:{part}") or {})
                )
    return final, gone


def _shown_path(path: tuple[str, ...]) -> str:
    """A path as the API server writes it: ``.spec.volumes[name="data"].emptyDir``.

    An entry of a value list is ``[value]``, never the value.
    """
    text = ""
    for key in path:
        kind, _, rest = key.partition(":")
        if kind == "f":
            text += f".{rest}"
        elif kind == "k":
            keys = json.loads(rest)
            text += "[" + ",".join(f"{n}={json.dumps(v)}" for n, v in keys.items()) + "]"
        else:
            text += _VALUE_NOT_SHOWN if kind == "v" else f"[{rest}]"
    return text


def lost_fields(
    before: dict[str, Any], after: dict[str, Any], gone: list[tuple[str, ...]]
) -> list[str]:
    """The paths of *gone* whose value is not in *after* any more.

    The API server fills in its default for some removed fields. When that
    is the value the object had, nothing was lost.
    """

    def at(obj: Any, path: tuple[str, ...]) -> Any:
        for key in path:
            obj = _child(obj, key)
        return obj

    return [_shown_path(path) for path in gone if at(before, path) != at(after, path)]


def _changes(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """The JSON merge patch (RFC 7386) from *old* to *new*."""
    patch: dict[str, Any] = {name: None for name in old if name not in new}
    for name, value in new.items():
        before = old.get(name, _MISSING)
        if isinstance(before, dict) and isinstance(value, dict):
            below = _changes(before, value)
            if below:
                patch[name] = below
        elif before != value:
            patch[name] = value
    return patch


def merge_patch(live: dict[str, Any], final: dict[str, Any]) -> dict[str, Any]:
    """The merge patch from *live* to *final*, tied to the state of *live*."""
    patch = _identity(live)
    changes = _changes(live, final)
    patch["metadata"].update(changes.pop("metadata", {}))
    return {**changes, **patch}
