# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The approval text of a write shows what MEHO sends, also for a call that MEHO refuses.

For five of the operations with a text
(:mod:`meho_backplane.operations.effect_sentence`), this file checks:

* ``pfsense.route.static.add``: the text shows the network address and the
  description that MEHO sends, not the forms the caller wrote;
* ``mssql.backup.database``: a database name that MEHO refuses keeps the card,
  and the text says that MEHO refuses it;
* ``winsrv.localuser.set``: the text of a call that MEHO refuses does not say
  "MEHO cannot undo this change.";
* ``topology.create_node``: the text names the check that the handler makes
  before it writes;
* ``gh.composite.sub_issue_move``: the text says that MEHO sends the database
  id of the child issue.

Each test also runs the code of the handler that the text speaks about.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.connectors.github.composites import _sub_issues
from meho_backplane.connectors.mssql import queries
from meho_backplane.connectors.mssql.session import MssqlIdentifierError
from meho_backplane.connectors.pfsense.ops_write import _validate_descr, _validate_network_cidr
from meho_backplane.connectors.winsrv import ops_localusers
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations.effect_sentence import SENTENCE_KEY
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.settings import get_settings
from meho_backplane.topology.nodes import InvalidNodeKindError, create_or_get_node
from tests.test_effect_sentences import _card, _operator

_NO_UNDO = "MEHO cannot undo this change."


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_typed_op_snapshot()
    reset_dispatcher_caches()
    yield
    clear_typed_op_snapshot()
    get_settings.cache_clear()
    reset_dispatcher_caches()


async def test_a_route_text_shows_the_network_and_the_description_that_meho_sends() -> None:
    written = {"network": "10.9.0.5/24", "gateway": "WAN_GW", "descr": "  to the test net  "}
    network = _validate_network_cidr(written["network"])
    descr = _validate_descr(written["descr"], default="")
    assert (network, descr) == ("10.9.0.0/24", "to the test net")

    card = await _card("pfsense.route.static.add", dict(written))

    sentence = card[SENTENCE_KEY]
    assert "10.9.0.5" not in sentence
    assert "when a route to 10.9.0.0/24 uses another gateway" in sentence
    assert "When a route to 10.9.0.0/24 through WAN_GW is there" in sentence
    assert (
        "adds the route to 10.9.0.0/24 through the gateway WAN_GW with the description "
        "'to the test net', saves"
    ) in sentence
    # The echo stays what the caller wrote.
    assert card["params_echo"]["network"] == "10.9.0.5/24"
    assert card["params_echo"]["descr"] == "  to the test net  "


@pytest.mark.parametrize("network", ["invalid", "10.9.0.0/99", "", 7, None])
async def test_a_route_text_shows_a_network_that_meho_refuses_as_the_caller_wrote_it(
    network: Any,
) -> None:
    with pytest.raises(ValueError, match="network must be"):
        _validate_network_cidr(network)

    card = await _card("pfsense.route.static.add", {"network": network, "gateway": "WAN_GW"})

    assert f"adds the route to {network} through the gateway WAN_GW" in card[SENTENCE_KEY]
    assert card["params_echo"]["descr"] == f"meho: static route {network}"


@pytest.mark.parametrize("database", ["sa\x00les", "sales\n", "\tsales", "sa\x1fles"])
async def test_a_backup_of_a_database_name_that_meho_refuses_keeps_its_card(
    database: str,
) -> None:
    path = "D:\\backup\\sales.bak"
    no_statement = patch.object(
        queries, "execute_statement", side_effect=AssertionError("a statement was sent")
    )
    with no_statement, pytest.raises(MssqlIdentifierError):
        await queries.backup_database(object(), None, database, path)

    card = await _card("mssql.backup.database", {"database": database, "path": path})

    assert set(card) == {SENTENCE_KEY, "params_echo"}
    assert card[SENTENCE_KEY] == (
        "MEHO refuses this call and sends nothing: a database name must have 1 to 128 "
        "characters and no control character."
    )
    assert card["params_echo"]["path"] == path


async def test_a_backup_of_a_database_name_that_meho_takes_still_shows_the_statement() -> None:
    card = await _card("mssql.backup.database", {"database": "sales", "path": "D:\\b\\s.bak"})
    assert "BACKUP DATABASE [sales] TO DISK = @P1 WITH INIT" in card[SENTENCE_KEY]
    assert card[SENTENCE_KEY].endswith(_NO_UNDO)


@pytest.mark.parametrize(
    "params",
    [
        {"name": "svc-backup"},
        {"name": "svc-backup", "full_name": None, "enabled": None},
    ],
)
async def test_a_local_user_call_that_meho_refuses_has_no_undo_sentence(
    params: dict[str, Any],
) -> None:
    nothing_runs = patch.object(
        ops_localusers, "pwsh_run", side_effect=AssertionError("a command was sent")
    )
    with nothing_runs, pytest.raises(ValueError, match="requires at least one attribute"):
        await ops_localusers.winsrv_localuser_set(object(), object(), dict(params))

    sentence = (await _card("winsrv.localuser.set", dict(params)))[SENTENCE_KEY]

    assert sentence == (
        "MEHO refuses this call and sends nothing: it needs at least one of full_name, "
        "description, password_never_expires or enabled."
    )
    assert "undo" not in sentence


async def test_a_local_user_call_that_meho_sends_keeps_the_undo_sentence() -> None:
    sentence = (await _card("winsrv.localuser.set", {"name": "svc-backup", "enabled": True}))[
        SENTENCE_KEY
    ]
    assert "runs Enable-LocalUser -Name 'svc-backup'" in sentence
    assert sentence.endswith(_NO_UNDO)


async def test_the_create_node_text_names_the_check_that_the_handler_makes() -> None:
    # The handler refuses a wrong kind before it uses its database session.
    with pytest.raises(InvalidNodeKindError):
        await create_or_get_node(
            object(),
            _operator(PrincipalKind.USER),
            kind="DNS Record!",
            name="www",
        )

    sentence = (await _card("topology.create_node", {"kind": "dns-record", "name": "www"}))[
        SENTENCE_KEY
    ]

    assert sentence.startswith(
        "MEHO checks that dns-record is a valid kind name, and that MEHO's topology graph "
        "does not hold the node 'www' of that kind more than once. When a check fails, MEHO "
        "refuses the call and changes nothing. Otherwise it adds the node 'www' of kind "
        "dns-record to the graph. "
    )
    assert sentence.endswith(f"It sends nothing to any target. {_NO_UNDO}")


async def test_the_move_text_says_that_meho_sends_the_database_id_of_the_child() -> None:
    sent: list[dict[str, Any]] = []

    async def _send(method: str, path: str, *, json: dict[str, Any], number: str) -> dict[str, Any]:
        sent.append({"method": method, "number": number, "json": json})
        return {}

    await _sub_issues._link(
        SimpleNamespace(send=_send),
        80,
        88,
        4_000_000_088,
        move=True,
    )
    assert sent == [
        {
            "method": "POST",
            "number": "80",
            "json": {"sub_issue_id": 4_000_000_088, "replace_parent": True},
        }
    ]

    sentence = (
        await _card(
            "gh.composite.sub_issue_move",
            {
                "owner": "example-org",
                "repo": "example-repo",
                "issue_number": 80,
                "sub_issue_number": 88,
            },
        )
    )[SENTENCE_KEY]

    assert "with the issue #88" not in sentence
    assert (
        "When #88 is a pull request or an issue of another repository, or GitHub gives no "
        "database id for it, MEHO refuses the call and sends nothing more. Otherwise it sends "
        "POST /repos/example-org/example-repo/issues/80/sub_issues to GitHub with sub_issue_id "
        f"set to the database id that GitHub gave for #88, and replace_parent=true. {_NO_UNDO}"
    ) in sentence
