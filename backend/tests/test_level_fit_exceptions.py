# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""No built-in operation is below the rule table, except the named lists.

The lists are in :mod:`meho_backplane.operations.level_exceptions`. Each
entry is one operation of one connector. An entry that stays above or at
the table fails here. ``tests/snapshots/level_exceptions.json`` lists every
member; the CI step "Judge the level exception lists against the base
branch" fails on a member that the base branch does not have
(``scripts/ci/level_exceptions_judge.py``).

The agent preview of every built-in operation is checked here too,
against the answers of main before the level move
(``tests/data/agent_preview_answers_on_main.json``).

Write the file again, from ``backend/``::

    MEHO_WRITE_LEVEL_EXCEPTIONS=1 uv run pytest -o tmp_path_retention_policy=failed \\
        tests/test_level_fit_exceptions.py::test_the_member_file_matches_the_lists
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import types
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from sqlalchemy import delete, select
from structlog.testing import capture_logs

from meho_backplane import connector_packages
from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.connector_packages import record_installed_connector_packages
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationPolicyOverride
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._lookup import lookup_descriptor
from meho_backplane.operations._request_preview import _is_previewable, preview_dispatch
from meho_backplane.operations.attribute_rules import LEVELS, facts_of, lowest_level
from meho_backplane.operations.level_exceptions import (
    AS_ON_MAIN,
    MOVES_WITH_SWITCH,
    NO_BLAST_RADIUS_PREVIEW_YET,
    ExceptionKey,
    member_rows,
    render_members,
)
from meho_backplane.operations.level_fit import is_built_in
from meho_backplane.operations.typed_register import (
    clear_typed_op_snapshot,
    register_typed_operation,
)
from meho_backplane.policy.store import connector_id_of
from meho_backplane.policy.who_approves import approvers_from_routes
from meho_backplane.settings import get_settings
from tests.approval_table import register_all_descriptors
from tests.test_operations_request_preview import _FakeTarget, _make_operator

#: The size of each list when it was made. Lower these numbers when an
#: operation leaves a list; never raise them.
_MOST_AS_ON_MAIN = 81
_MOST_NO_PREVIEW = 110
_MOST_MOVES_WITH_SWITCH = 8
#: The operations that are not in the saved answers of main; each has its own test.
_NOT_IN_SAVED_ANSWERS = frozenset({"policy-registry-1.x policy.switch_on"})

_MEMBER_FILE = Path(__file__).parent / "snapshots" / "level_exceptions.json"
_WRITE_ENV = "MEHO_WRITE_LEVEL_EXCEPTIONS"

_PACKAGE_FOLDER = "zt_level_widgets"
_PACKAGE_MODULE = f"meho_backplane.connectors.{_PACKAGE_FOLDER}"


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    # The policy operations register only while this switch is on.
    monkeypatch.setenv("POLICY_CLASSIFICATION", "true")
    get_settings.cache_clear()
    # The suite keeps the rows of its first registration pass; run a fresh one.
    clear_typed_op_snapshot()
    yield
    clear_typed_op_snapshot()
    get_settings.cache_clear()


def _built_in(descriptors: list[EndpointDescriptor]) -> dict[ExceptionKey, EndpointDescriptor]:
    """The built-in rows by connector and op id: owned by MEHO's own code, not by a package."""
    return {
        (connector_id_of(d), d.op_id): d
        for d in descriptors
        if d.tenant_id is None and is_built_in(d.handler_ref or "")
    }


def _below(rows: dict[ExceptionKey, EndpointDescriptor]) -> dict[ExceptionKey, tuple[str, bool]]:
    """The rows whose level is below the table, with their level and approval mark."""
    return {
        key: (row.safety_level, bool(row.requires_approval))
        for key, row in rows.items()
        if LEVELS.index(row.safety_level) < LEVELS.index(lowest_level(facts_of(row)).level)
    }


def test_the_lists_never_grow() -> None:
    assert len(AS_ON_MAIN) <= _MOST_AS_ON_MAIN
    assert len(NO_BLAST_RADIUS_PREVIEW_YET) <= _MOST_NO_PREVIEW
    assert len(MOVES_WITH_SWITCH) <= _MOST_MOVES_WITH_SWITCH


def test_the_lists_do_not_overlap_and_every_move_with_the_switch_is_pinned() -> None:
    assert not NO_BLAST_RADIUS_PREVIEW_YET & MOVES_WITH_SWITCH
    assert set(AS_ON_MAIN) >= MOVES_WITH_SWITCH


def test_each_pin_is_a_level_and_an_approval_mark() -> None:
    for key, (level, approval) in AS_ON_MAIN.items():
        assert level in LEVELS, key
        assert isinstance(approval, bool), key


def test_the_member_file_matches_the_lists() -> None:
    text = render_members()
    if os.environ.get(_WRITE_ENV) == "1":
        _MEMBER_FILE.write_text(text, encoding="utf-8")
    assert _MEMBER_FILE.read_text(encoding="utf-8") == text, (
        f"{_MEMBER_FILE.name} differs from operations/level_exceptions.py; write it again "
        f"with {_WRITE_ENV}=1 (see this module's text)"
    )
    assert len(member_rows()) == (
        len(AS_ON_MAIN) + len(NO_BLAST_RADIUS_PREVIEW_YET) + len(MOVES_WITH_SWITCH)
    )


@pytest.mark.asyncio
async def test_no_built_in_operation_is_below_the_table_but_the_listed_ones() -> None:
    rows = _built_in(await register_all_descriptors())
    below = _below(rows)
    no_preview = {
        key
        for key in NO_BLAST_RADIUS_PREVIEW_YET - set(AS_ON_MAIN)
        if below.get(key) == ("dangerous", True)
        and lowest_level(facts_of(rows[key])).level == "destructive"
    }
    assert set(below) - set(AS_ON_MAIN) <= no_preview
    for key, pinned in AS_ON_MAIN.items():
        assert below.get(key) == pinned, key
    assert set(below) >= NO_BLAST_RADIUS_PREVIEW_YET


async def _package_handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    del target, params
    return {"ok": True}


@pytest.mark.asyncio
async def test_a_package_operation_with_a_missing_fact_is_not_counted_as_built_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An installed package operation at ``safe`` with one missing fact registers with a warning."""
    module = types.ModuleType(_PACKAGE_MODULE)
    monkeypatch.setattr(_package_handler, "__module__", _PACKAGE_MODULE)
    setattr(module, _package_handler.__name__, _package_handler)
    monkeypatch.setitem(sys.modules, _PACKAGE_MODULE, module)
    monkeypatch.setattr(connector_packages, "_installed_folders", {})
    record_installed_connector_packages({_PACKAGE_FOLDER: "zt-level-widgets"})
    await register_all_descriptors()
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    with capture_logs() as logs:
        async with get_sessionmaker()() as session:
            await register_typed_operation(
                product="ztlevel",
                version="1.x",
                impl_id="ztlevel-api",
                op_id="ztlevel.widget.list",
                handler=_package_handler,
                summary="List the widgets.",
                description="Lists the widgets of a made-up product.",
                parameter_schema={"type": "object", "properties": {}},
                when_to_use=None,
                safety_level="safe",
                requires_approval=False,
                embedding_service=embedding,
                effect="read",
                deletes=False,
                cannot_be_undone=False,
                runs_caller_code=False,
                turns_off_safeguard=False,
                credential="none",
                changes_rights=False,
                caller_address=False,
                session=session,
            )
            await session.commit()
    warnings = [entry for entry in logs if entry.get("event") == "operation_facts_warning"]
    assert [(w["op_id"], w["reason"]) for w in warnings] == [
        ("ztlevel.widget.list", "leaves out interrupts_service")
    ]
    async with get_sessionmaker()() as session:
        descriptors = list((await session.execute(select(EndpointDescriptor))).scalars())
    rows = [d for d in descriptors if d.op_id == "ztlevel.widget.list"]
    assert len(rows) == 1
    assert rows[0].tenant_id is None
    assert (rows[0].safety_level, rows[0].requires_approval) == ("safe", False)
    built_in = _built_in(descriptors)
    assert ("ztlevel-api-1.x", "ztlevel.widget.list") not in built_in
    assert ("ztlevel-api-1.x", "ztlevel.widget.list") not in _below(built_in)


_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007749")

#: The operations with an input that holds an address the target connects to:
#: the SQL Server backup path (it can be a network share), the DNS forwarders,
#: the time servers, and the issuer URL of a Google identity provider. The
#: input carries the address mark. The address rule keeps every call waiting
#: for a person, also with an override that turns approval off, and the
#: waiting call gets the agent preview. Each names the stored overrides and
#: the ``CUSTOM_POLICY`` values where the mark opens its preview with the
#: switch off and main gave none: an override that turns approval off, with
#: ``CUSTOM_POLICY`` off. The SQL Server backup and restore are the same kind
#: of case as the other three.
_APPROVAL_OFF = (("tenant_false", "false"), ("install_false", "false"))
_ADDRESS_FROM_CALLER: dict[str, tuple[tuple[str, str], ...]] = {
    "gcloud-rest-1.0 gcloud.iam.workload_identity_pools.providers.create": _APPROVAL_OFF,
    "mssql-tds-2022.x mssql.backup.database": _APPROVAL_OFF,
    "mssql-tds-2022.x mssql.backup.restore": _APPROVAL_OFF,
    "windns-ssh-2016.x windns.forwarder.set": _APPROVAL_OFF,
    "winsrv-ssh-2022.x winsrv.time.set": _APPROVAL_OFF,
}


#: The operation that previews with ``PREVIEW_TYPED_WRITES`` on and did
#: not on main: it was a ``safe`` operation there and waits after the move.
_NEW_PREVIEW_WITH_SWITCH_ON = [
    (
        "gh-rest-3",
        "gh.composite.sub_issue_move",
        _FakeTarget(product="gh", version="3"),
        {
            "owner": "example-org",
            "repo": "example-repo",
            "issue_number": 80,
            "sub_issue_number": 88,
        },
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_policy", ["false", "true"])
@pytest.mark.parametrize(
    ("connector_id", "op_id", "target", "params"),
    _NEW_PREVIEW_WITH_SWITCH_ON,
    ids=[case[1] for case in _NEW_PREVIEW_WITH_SWITCH_ON],
)
async def test_the_new_preview_with_the_switch_on_sends_nothing_to_the_target(
    monkeypatch: pytest.MonkeyPatch,
    custom_policy: str,
    connector_id: str,
    op_id: str,
    target: Any,
    params: dict[str, Any],
) -> None:
    await register_all_descriptors()
    monkeypatch.setenv("PREVIEW_TYPED_WRITES", "true")
    monkeypatch.setenv("CUSTOM_POLICY", custom_policy)
    get_settings.cache_clear()
    agent = _make_operator(
        sub="agent:preview", principal_kind=PrincipalKind.AGENT, client_id="agent:preview"
    )
    with respx.mock(assert_all_called=False) as router:
        answer = await preview_dispatch(
            operator=agent, connector_id=connector_id, op_id=op_id, target=target, params=params
        )
    assert answer["status"] == "ok", (answer.get("error"), answer.get("extras"))
    assert answer["preview_hash"]
    assert router.calls.call_count == 0


_ON_MAIN = Path(__file__).parent / "data" / "agent_preview_answers_on_main.json"

#: The stored overrides, in the group order of the file: none, then
#: ``requires_approval`` true or false, stored for the tenant or for the install.
_OVERRIDES: tuple[tuple[str, bool | None, bool], ...] = (
    ("none", None, False),
    ("tenant_true", True, True),
    ("tenant_false", False, True),
    ("install_true", True, False),
    ("install_false", False, False),
)

#: The pairs of ``CUSTOM_POLICY`` and ``PREVIEW_TYPED_WRITES``, in the column order of a group.
_SWITCHES = (("false", "false"), ("true", "false"), ("false", "true"), ("true", "true"))

#: The operation whose answer may differ from the file, and why. It was a
#: ``safe`` operation on main and waits after the level move; with the switch
#: on, a waiting operation previews. So it differs exactly where main gave
#: no preview with the switch on.
_ALLOWED = {
    "gh-rest-3 gh.composite.sub_issue_move": "safe on main; it waits after the move",
}
_ALLOWED_DIFFERENCES = {
    (key, override, custom_policy, "true")
    for key in _ALLOWED
    for override in ("none", "tenant_false", "install_false")
    for custom_policy in ("false", "true")
}

#: The 16 operations that got the approval mark in their code with the level
#: move. With ``PREVIEW_TYPED_WRITES`` off, the mark opens their agent
#: preview, as it does for every other operation that needs approval; main
#: gave them none. Each names the stored overrides and the ``CUSTOM_POLICY``
#: values where its preview opens with the switch off.
_FOUR = (("none", "false"), ("none", "true"), ("tenant_false", "true"), ("install_false", "true"))
_NO_OVERRIDE = (("none", "false"),)
_PREVIEW_OPENED: dict[str, tuple[tuple[str, str], ...]] = {
    "bind9-ssh-9.x bind9.config.reload": _FOUR,
    "gh-rest-3 gh.composite.sub_issue_move": _FOUR,
    "hyperv-ssh-2022.x hyperv.power.stop": _FOUR,
    "linux-ssh-1.x linux.service.control": _FOUR,
    "msad-ssh-2022.x msad.computer.unjoin": _NO_OVERRIDE,
    "msad-ssh-2022.x msad.user.disable": _NO_OVERRIDE,
    "mssql-tds-2022.x mssql.backup.database": _FOUR,
    "pfsense-ssh-2.7 pfsense.route.static.add": _FOUR,
    "topology-graph-1.x topology.annotate": _FOUR,
    "topology-graph-1.x topology.bulk_import": _FOUR,
    "topology-graph-1.x topology.create_node": _FOUR,
    "topology-graph-1.x topology.delete_node": (("none", "false"), ("none", "true")),
    "topology-graph-1.x topology.unannotate": _FOUR,
    "winsrv-ssh-2022.x winsrv.localuser.set": _NO_OVERRIDE,
    "winsrv-ssh-2022.x winsrv.service.stop": _FOUR,
    "winsrv-ssh-2022.x winsrv.storage.disk.format": _FOUR,
}
#: The operation that declares "changes rights" with its level move, from
#: ``caution`` to ``dangerous``: ``msad.ou.move`` (the object takes the
#: inherited rights of its new parent). With ``CUSTOM_POLICY`` on, a change of
#: rights in a target system waits for a person, and the waiting call gets the
#: agent preview, also with an override that turns approval off. The compare
#: file holds ``unavailable`` for these cells. Its approval mark stays off, so
#: with ``CUSTOM_POLICY`` off the answer is the compare file's.
_CUSTOM_POLICY_ON = (("none", "true"), ("tenant_false", "true"), ("install_false", "true"))
_CHANGES_RIGHTS: dict[str, tuple[tuple[str, str], ...]] = {
    "msad-ssh-2022.x msad.ou.move": _CUSTOM_POLICY_ON,
}
_ALLOWED_DIFFERENCES |= {
    (key, override, custom_policy, "false")
    for opened in (_PREVIEW_OPENED, _ADDRESS_FROM_CALLER, _CHANGES_RIGHTS)
    for key, cells in opened.items()
    for override, custom_policy in cells
}


async def _store_overrides(
    rows: list[EndpointDescriptor], value: bool | None, tenant: bool
) -> None:
    """Replace every stored override with one per row (none when *value* is ``None``)."""
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(delete(OperationPolicyOverride))
        if value is None:
            return
        for row in rows:
            session.add(
                OperationPolicyOverride(
                    tenant_id=_TENANT if tenant else None,
                    product=row.product,
                    version=row.version,
                    impl_id=row.impl_id,
                    op_id=row.op_id,
                    requires_approval=value,
                    reason="compare with main",
                    set_by_sub="test",
                    set_at=datetime.now(UTC),
                )
            )


@pytest.mark.asyncio
async def test_an_agent_gets_the_preview_answer_it_got_on_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every operation, five stored overrides, four switch pairs, against main's answers.

    An operation that the file does not name is not judged, and one that the
    file names but that is gone is passed over, so the file never blocks a
    later change. Only ``_ALLOWED_DIFFERENCES`` may differ, and all of them do.
    Each of them opens a preview where main gave none: an operation of
    ``_PREVIEW_OPENED``, ``_ADDRESS_FROM_CALLER`` or ``_CHANGES_RIGHTS``, in
    its cells.
    """
    on_main = json.loads(_ON_MAIN.read_text(encoding="utf-8"))["answers"]
    rows = [d for d in await register_all_descriptors() if d.tenant_id is None]
    differ: set[tuple[str, str, str, str]] = set()
    for group, (override, value, tenant) in enumerate(_OVERRIDES):
        await _store_overrides(rows, value, tenant)
        for column, (custom_policy, switch) in enumerate(_SWITCHES):
            monkeypatch.setenv("CUSTOM_POLICY", custom_policy)
            monkeypatch.setenv("PREVIEW_TYPED_WRITES", switch)
            get_settings.cache_clear()
            reset_dispatcher_caches()
            for row in rows:
                key = f"{connector_id_of(row)} {row.op_id}"
                if key not in on_main:
                    continue
                seen = await lookup_descriptor(
                    tenant_id=_TENANT,
                    product=row.product,
                    version=row.version,
                    impl_id=row.impl_id,
                    op_id=row.op_id,
                )
                assert seen is not None, key
                expected = on_main[key].split()[group][column] == "1"
                if _is_previewable(seen) is not expected:
                    assert not expected, (key, override, custom_policy, switch)
                    differ.add((key, override, custom_policy, switch))
    await _store_overrides(rows, None, False)
    assert differ == _ALLOWED_DIFFERENCES, sorted(differ ^ _ALLOWED_DIFFERENCES)


#: The agent preview of ``msad.ou.move``, called with its params, for each
#: pair of ``CUSTOM_POLICY`` and ``PREVIEW_TYPED_WRITES`` and no stored
#: override. With ``PREVIEW_TYPED_WRITES`` on, it opens. With both switches
#: off, it is ``unavailable``. With ``CUSTOM_POLICY`` on, every call waits for
#: a person, and the waiting call gets the preview (``_CHANGES_RIGHTS``).
_AD_MOVE_PREVIEW_OPENS = [
    ("false", "false", False),
    ("true", "false", True),
    ("false", "true", True),
    ("true", "true", True),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("custom_policy", "switch", "opens"), _AD_MOVE_PREVIEW_OPENS)
async def test_the_ad_move_preview_opens_with_the_switch_on(
    monkeypatch: pytest.MonkeyPatch, custom_policy: str, switch: str, opens: bool
) -> None:
    await register_all_descriptors()
    monkeypatch.setenv("CUSTOM_POLICY", custom_policy)
    monkeypatch.setenv("PREVIEW_TYPED_WRITES", switch)
    get_settings.cache_clear()
    reset_dispatcher_caches()
    agent = _make_operator(
        sub="agent:preview", principal_kind=PrincipalKind.AGENT, client_id="agent:preview"
    )
    params = {"identity": "OU=Web,DC=example,DC=test", "target_path": "OU=Apps,DC=example,DC=test"}
    with respx.mock(assert_all_called=False) as router:
        answer = await preview_dispatch(
            operator=agent,
            connector_id="msad-ssh-2022.x",
            op_id="msad.ou.move",
            target=_FakeTarget(product="msad", version="2022.x"),
            params=params,
        )
    assert router.calls.call_count == 0
    if opens:
        assert answer["status"] == "ok", (answer.get("error"), answer.get("extras"))
        assert answer["preview_hash"]
        return
    assert answer["status"] == "unavailable", answer
    assert answer["extras"]["error_code"] == "preview_unavailable"


#: The two fields of a preview answer that are keyed digests: the key is made
#: new in every process, so they differ between two runs of the same tree.
_KEYED_FIELDS = frozenset({"preview_hash", "params_digest"})
#: The fields of a moved operation's answer that name the row in force.
_LEVEL_FIELDS = frozenset({"safety_level", "requires_approval", "policy_reason", "policy_verdict"})
#: The two fields that ``POLICY_ENGINE_SHADOW`` adds to a preview answer.
#: For a moved operation they name the row in force too.
_SHADOW_FIELDS = frozenset({"policy_rule", "approvers"})
#: The fields of the preview itself. Only an operation of ``_PREVIEW_OPENED``
#: may differ in them: main answered ``unavailable``, and it previews.
_PREVIEW_FIELDS = frozenset(
    {
        "status",
        "error",
        "extras",
        "method",
        "resolved_path",
        "redacted_body",
        "plan_shown",
        "plan_note",
    }
)


#: The one operation of ``_PREVIEW_OPENED`` that takes no params. Called with
#: no params, it previews; every other one is refused for its missing params.
_OPENS_WITH_NO_PARAMS = "bind9-ssh-9.x bind9.config.reload"


def _check_opened_answer(key: str, answer: dict[str, Any], *, has_hash: bool) -> None:
    """The answer of an operation of ``_PREVIEW_OPENED``, called with no params."""
    if key == _OPENS_WITH_NO_PARAMS:
        assert answer["status"] == "ok", (key, answer.get("error"))
        assert answer["method"] == "COMPOSITE", key
        assert has_hash, key
        return
    assert not has_hash, key
    assert answer["status"] == "error", (key, answer["status"])
    assert answer["extras"]["error_code"] == "invalid_params", key


async def _full_preview_answers(
    rows: list[EndpointDescriptor],
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """The whole agent preview answer of each row, without the keyed fields.

    An agent of the tenant, a target that matches the row's product and
    version, no params. The same steps made the stored answers of main.
    The set holds the rows whose answer has a ``preview_hash``.
    """
    agent = _make_operator(
        sub="agent:preview", principal_kind=PrincipalKind.AGENT, client_id="agent:preview"
    ).model_copy(update={"tenant_id": _TENANT})
    answers: dict[str, dict[str, Any]] = {}
    with_hash: set[str] = set()
    for row in sorted(rows, key=lambda r: (connector_id_of(r), r.op_id)):
        connector_id = connector_id_of(row)
        target = _FakeTarget(product=row.product, version=row.version, name="t1", host="t1.test")
        with respx.mock(assert_all_called=False):
            answer = await preview_dispatch(
                operator=agent, connector_id=connector_id, op_id=row.op_id, target=target, params={}
            )
        plain = json.loads(json.dumps(answer, default=str, sort_keys=True))
        key = f"{connector_id} {row.op_id}"
        answers[key] = {k: v for k, v in plain.items() if k not in _KEYED_FIELDS}
        if plain.get("preview_hash"):
            with_hash.add(key)
    return answers, with_hash


def _sha256(answer: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(answer, sort_keys=True).encode("utf-8")).hexdigest()


def _rule_in_force(
    on_main: dict[str, Any], main_rule: dict[str, Any] | None, level: str, verdict: str
) -> dict[str, Any] | None:
    """The ``policy_rule`` that a moved op's answer gives at the level in force.

    When the verdict stays, it is main's rule with the new level word. When
    the verdict changes, it is the rule of a call made with a token, at the
    new level.
    """
    if verdict != on_main["policy_verdict"]:
        return {
            "decided": False,
            "rule_id": "token_runs_only_safe",
            "source": "floor",
            "text": (
                f"risk level {level}: a call made with a token runs only safe operations at once"
            ),
        }
    if main_rule is None:
        return None
    old = f"risk level {on_main['safety_level']}:"
    return {**main_rule, "text": main_rule["text"].replace(old, f"risk level {level}:")}


@pytest.mark.asyncio
@pytest.mark.parametrize("shadow", ["false", "true"])
async def test_the_whole_preview_answer_is_main_s_but_the_level_in_force(
    monkeypatch: pytest.MonkeyPatch, shadow: str
) -> None:
    """Switch off: every answer equals main's; a moved op differs only in its level fields.

    An operation of ``_PREVIEW_OPENED`` differs in its preview fields too:
    main answered ``unavailable``, and it previews.

    A moved op's ``safety_level`` and ``requires_approval`` are those of the
    row in force, its ``policy_verdict`` is the one its row in force gives,
    and its ``policy_reason`` is main's text with the new level word and the
    new verdict word. With ``POLICY_ENGINE_SHADOW`` on, two more fields name
    the row in force: ``approvers`` lists who may approve at the level in
    force, and ``policy_rule`` is main's rule with the new level word.
    """
    monkeypatch.setenv("CUSTOM_POLICY", "false")
    monkeypatch.setenv("PREVIEW_TYPED_WRITES", "false")
    monkeypatch.setenv("POLICY_ENGINE_SHADOW", shadow)
    get_settings.cache_clear()
    on = shadow == "true"
    stored = json.loads(_ON_MAIN.read_text(encoding="utf-8"))
    moved = stored["full_answers_moved"]
    rows = [d for d in await register_all_descriptors() if d.tenant_id is None]
    reset_dispatcher_caches()
    answers, with_hash = await _full_preview_answers(rows)
    assert len(moved) == 100
    assert set(moved) <= set(answers), sorted(set(moved) - set(answers))
    # One digest for the answers of every operation that did not move, as one
    # sorted JSON object; on a difference, the digest of each answer of this
    # run is listed, to compare with a dump of main.
    assert set(answers) - set(stored["answers"]) == _NOT_IN_SAVED_ANSWERS
    unmoved = {
        key: answer
        for key, answer in sorted(answers.items())
        if key not in moved and key not in _NOT_IN_SAVED_ANSWERS
    }
    digest = stored["unmoved_answers_sha256_shadow" if on else "unmoved_answers_sha256"]
    assert _sha256(unmoved) == digest, "\n".join(
        f"{key} {_sha256(answer)}" for key, answer in unmoved.items()
    )
    verdict_changed = set()
    for key, answer in answers.items():
        if key not in moved:
            continue
        on_main = moved[key]
        differ = {f for f in set(answer) | set(on_main) if answer.get(f) != on_main.get(f)}
        allowed = _LEVEL_FIELDS | _SHADOW_FIELDS if on else _LEVEL_FIELDS
        if key in _PREVIEW_OPENED:
            assert on_main["status"] == "unavailable", key
            _check_opened_answer(key, answer, has_hash=key in with_hash)
            allowed |= _PREVIEW_FIELDS
        assert differ <= allowed, (key, sorted(differ - allowed))
        connector_id, op_id = key.split(" ")
        row = next(r for r in rows if connector_id_of(r) == connector_id and r.op_id == op_id)
        in_force = await lookup_descriptor(
            tenant_id=_TENANT,
            product=row.product,
            version=row.version,
            impl_id=row.impl_id,
            op_id=op_id,
        )
        assert in_force is not None, key
        assert answer["safety_level"] == in_force.safety_level, key
        assert answer["requires_approval"] == in_force.requires_approval, key
        # An op that ran at once on main waits when its row in force needs approval
        # or is above ``safe``; every other verdict (a wait, a refusal) stays.
        waits = in_force.requires_approval or in_force.safety_level != "safe"
        ran_at_once = on_main["policy_verdict"] == "auto-execute"
        expected = "needs-approval" if ran_at_once and waits else on_main["policy_verdict"]
        assert answer["policy_verdict"] == expected, key
        assert answer["policy_reason"] == (
            on_main["policy_reason"]
            .replace(f"({on_main['safety_level']})", f"({in_force.safety_level})")
            .replace(f"verdict={on_main['policy_verdict']}", f"verdict={expected}")
        ), key
        if on:
            assert answer["policy_rule"] == _rule_in_force(
                on_main,
                stored["policy_rules_moved_shadow"][key],
                in_force.safety_level,
                expected,
            ), key
            who = approvers_from_routes(
                None,
                connector_id=connector_id,
                op_id=op_id,
                level=in_force.safety_level,
                category=in_force.policy_category,
                install_category=in_force.policy_install_category,
            )
            assert answer["approvers"] == (
                list(who.groups) if expected == "needs-approval" else []
            ), key
        if answer["policy_verdict"] != on_main["policy_verdict"]:
            verdict_changed.add(key)
    assert verdict_changed == {"gh-rest-3 gh.composite.sub_issue_move"}


@pytest.mark.asyncio
async def test_the_preview_answer_of_the_switch_on_operation_waits_at_its_own_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``policy.switch_on`` is not in the saved answers of main: its own answer waits."""
    monkeypatch.setenv("CUSTOM_POLICY", "false")
    monkeypatch.setenv("PREVIEW_TYPED_WRITES", "false")
    get_settings.cache_clear()
    stored = json.loads(_ON_MAIN.read_text(encoding="utf-8"))
    rows = [
        d
        for d in await register_all_descriptors()
        if d.tenant_id is None and d.op_id == "policy.switch_on"
    ]
    reset_dispatcher_caches()
    answers, _ = await _full_preview_answers(rows)
    assert set(answers) == _NOT_IN_SAVED_ANSWERS
    assert not set(answers) & set(stored["answers"])
    answer = answers["policy-registry-1.x policy.switch_on"]
    assert (answer["safety_level"], answer["requires_approval"]) == ("dangerous", True)
    assert answer["policy_verdict"] == "needs-approval", answer
