# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Azure and Entra ID risk-level page, and the rule that public cloud connectors are typed.

The freshness of the page is checked in ``test_reference_docs_drift.py``. Here:
the page names every operation, it stops on data it has no words for, and no
public cloud connector takes operations from an imported API file
(``docs/decisions/2026-12-24-public-cloud-connectors-typed-only.md``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from scripts.cloud_risk_levels import (
    APPROVAL_TABLE_RELPATH,
    join_rows,
    needs_approval,
    render_cloud_risk_levels,
)

from meho_backplane.connectors.azure.connector import AzureConnector
from meho_backplane.connectors.azure.typed_ops import AZURE_TYPED_OPS
from meho_backplane.connectors.entra.connector import EntraConnector
from meho_backplane.connectors.entra.typed_ops import ENTRA_TYPED_OPS
from meho_backplane.connectors.gcloud import GcloudConnector
from meho_backplane.operations.ingest.catalog import load_catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AZURE_ID = "azure-arm-2026.10"
_CLOUD_CONNECTORS = (AzureConnector, EntraConnector, GcloudConnector)


def _approval_table() -> list[dict[str, Any]]:
    table: list[dict[str, Any]] = json.loads(
        (_REPO_ROOT / APPROVAL_TABLE_RELPATH).read_text(encoding="utf-8")
    )
    return table


def _row(**changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "op_id": "azure.demo.change",
        "connector_id": _AZURE_ID,
        "answer": {"person": "wait", "personal_agent": "wait", "service_agent": "wait"},
        "level_in_force": {
            "normal": "dangerous",
            "high_risk": "dangerous",
            "every_call_waits": False,
        },
        "never_covered": [],
    }
    return {**row, **changes}


def test_the_page_lists_every_operation_once() -> None:
    page = render_cloud_risk_levels(_REPO_ROOT)
    lists = page[page.index("## All Azure operations") :]
    listed = re.findall(r"^\| `[a-z_]+` \| `([a-z0-9_.]+)` \|", lists, flags=re.MULTILINE)
    assert sorted(listed) == sorted(op.op_id for op in [*AZURE_TYPED_OPS, *ENTRA_TYPED_OPS])


def test_the_page_never_shows_a_lower_level_than_the_code() -> None:
    levels = ("safe", "caution", "dangerous", "destructive")
    page = render_cloud_risk_levels(_REPO_ROOT)
    for op in [*AZURE_TYPED_OPS, *ENTRA_TYPED_OPS]:
        match = re.search(
            rf"^\| `[a-z_]+` \| `{re.escape(op.op_id)}` \| `(\w+)` \| (.+) \|$", page, re.M
        )
        assert match is not None, op.op_id
        assert levels.index(match[1]) >= levels.index(op.safety_level), op.op_id
        assert (match[2] == "no") is not op.requires_approval, op.op_id


@pytest.mark.parametrize(
    ("changes", "text"),
    [
        ({}, "yes"),
        ({"never_covered": ["credential"]}, "yes, on every call"),
        (
            {"answer": {"person": "run", "personal_agent": "wait", "service_agent": "wait"}},
            "yes, except in the web console",
        ),
        ({"answer": {"person": "run", "personal_agent": "run", "service_agent": "run"}}, "no"),
    ],
)
def test_needs_approval_words(changes: dict[str, Any], text: str) -> None:
    assert needs_approval(_row(**changes)) == text


@pytest.mark.parametrize(
    "level",
    [
        {"normal": "destructive", "high_risk": "destructive", "every_call_waits": False},
        {"normal": "dangerous", "high_risk": "dangerous", "every_call_waits": True},
    ],
)
def test_a_call_that_no_grant_covers_says_so(level: dict[str, Any]) -> None:
    assert needs_approval(_row(level_in_force=level)) == "yes, on every call"


@pytest.mark.parametrize("answer", ["refuse", "", None])
def test_an_answer_with_no_words_stops_the_page(answer: str | None) -> None:
    row = _row(answer={"person": answer, "personal_agent": "wait", "service_agent": "wait"})
    with pytest.raises(ValueError, match=r"azure\.demo\.change: no words"):
        needs_approval(row)


def test_a_stale_approval_table_stops_the_page() -> None:
    table = _approval_table()
    missing = [row for row in table if row["op_id"] != "azure.about"]
    with pytest.raises(ValueError, match=r"stale for \['azure\.about'\]"):
        join_rows(_AZURE_ID, AZURE_TYPED_OPS, missing)
    with pytest.raises(ValueError, match=r"stale for \['azure\.demo\.change'\]"):
        join_rows(_AZURE_ID, AZURE_TYPED_OPS, [*table, _row()])
    with pytest.raises(ValueError, match="stale"):
        join_rows(_AZURE_ID, AZURE_TYPED_OPS, [])


@pytest.mark.parametrize("connector", _CLOUD_CONNECTORS, ids=lambda c: str(c.product))
def test_a_public_cloud_connector_takes_no_imported_operations(connector: Any) -> None:
    """The decision record's rule. Ingest and dispatch both read this mark."""
    assert connector.accepts_ingested_operations is False
    specs = [
        entry
        for entry in load_catalog().entries
        if entry.product == connector.product and (entry.upstream or entry.spec_resource)
    ]
    assert specs == []
