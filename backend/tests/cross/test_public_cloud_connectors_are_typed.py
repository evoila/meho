# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A public cloud connector takes no operations from an imported API file.

The rule is in
``docs/decisions/2026-12-24-public-cloud-connectors-typed-only.md``. A new
public cloud connector of this repository joins ``_CLOUD_CONNECTORS``.
"""

from __future__ import annotations

from typing import Any

import pytest

from meho_backplane.connectors.gcloud import GcloudConnector
from meho_backplane.operations.ingest.catalog import load_catalog

_CLOUD_CONNECTORS = (GcloudConnector,)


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
