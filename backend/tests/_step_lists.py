# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A test that needs its own step lists puts the lists of before back.

The step lists of the multi-step operations
(:mod:`meho_backplane.operations.governed_subops`) are kept for the whole
test process. A built-in operation declares its list one time, at import or
in its registrar. In a test process, a later run of the registrars only
copies the stored rows, so it does not declare the lists again. A test that
clears the lists and leaves them empty takes them away from every test that
runs after it in the same process.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from meho_backplane.operations.governed_subops import (
    register_governed_subops,
    registered_governed_subop_surfaces,
    reset_governed_subop_registry,
)


@contextmanager
def own_step_lists() -> Iterator[None]:
    """Start with no step list; at the end, put back the lists that were there before."""
    before = registered_governed_subop_surfaces()
    reset_governed_subop_registry()
    try:
        yield
    finally:
        reset_governed_subop_registry()
        for (_, composite_op_id), surface in before.items():
            register_governed_subops(
                composite_op_id=composite_op_id,
                connector_id=surface.connector_id,
                sub_op_ids=surface.sub_op_ids,
            )
