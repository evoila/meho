# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A write operation takes every value its target can hold, so an old state can be set back.

The test sends a value through the operation's own input check.
"""

from __future__ import annotations

from typing import Any

import pytest

from meho_backplane.connectors.kubernetes.ops_write_meta import WRITE_CAUTION_OPS
from meho_backplane.operations._validate import validate_params

_OPS: dict[str, Any] = {op.op_id: op for op in WRITE_CAUTION_OPS}


def _refused(op_id: str, params: dict[str, Any]) -> bool:
    return validate_params(_OPS[op_id].parameter_schema, params) != []


@pytest.mark.parametrize(
    ("replicas", "refused"), [(1001, False), (2147483647, False), (2147483648, True), (-1, True)]
)
def test_scale_takes_every_replica_count_of_the_api(replicas: int, refused: bool) -> None:
    params = {"name": "web", "namespace": "shop", "replicas": replicas}
    assert _refused("k8s.scale", params) is refused
