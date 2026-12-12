# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Run the registrars against stand-ins of the two registration helpers.

A test that reads what the registrars register, without a database, puts a
stand-in in the place of ``register_typed_operation`` and
``register_composite_operation``. Connector modules bind the helpers at
their import and inside the registrar, so the swap covers every loaded
module.

A registrar can load a module for the first time while the swap is on. That
module takes the stand-in at its import. So the end of the swap also looks
at every module that was loaded since the swap began, and binds the real
helper wherever such a module holds a stand-in. A stand-in that stays bound
in one module would make that module register nothing for the rest of the
test process.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import meho_backplane.operations.typed_register as typed_register


@contextmanager
def registration_helpers_swapped(
    typed_stand_in: Callable[..., Any], composite_stand_in: Callable[..., Any]
) -> Iterator[None]:
    """Bind the stand-ins in every loaded module; at the end, bind the real helpers again."""
    real_typed = typed_register.register_typed_operation
    real_composite = typed_register.register_composite_operation
    loaded_at_the_start = list(sys.modules.values())
    bound = _bind(
        loaded_at_the_start, {real_typed: typed_stand_in, real_composite: composite_stand_in}
    )
    try:
        yield
    finally:
        for module, name, real in bound:
            setattr(module, name, real)
        seen = {id(module) for module in loaded_at_the_start}
        loaded_since = [module for module in list(sys.modules.values()) if id(module) not in seen]
        _bind(loaded_since, {typed_stand_in: real_typed, composite_stand_in: real_composite})


def _bind(modules: Iterable[Any], swaps: Mapping[Any, Any]) -> list[tuple[Any, str, Any]]:
    """In *modules*, bind each name that holds a key of *swaps* to its value.

    Returns each changed place with the object it held: the module, the name
    and that object.
    """
    changed: list[tuple[Any, str, Any]] = []
    for module in modules:
        names = getattr(module, "__dict__", None)
        if not isinstance(names, dict):
            continue
        for name, current in list(names.items()):
            for old, new in swaps.items():
                if current is old:
                    setattr(module, name, new)
                    changed.append((module, name, old))
    return changed
