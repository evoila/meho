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

Each name gets back the helper it held: a module loaded ahead of the swap
gets the object of its name from the start, and a module loaded during it
gets the helper of the same name. So one stand-in may stand for both
helpers.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import meho_backplane.operations.typed_register as typed_register

#: The two registration helpers, by the name a module binds them under.
_HELPER_NAMES = ("register_typed_operation", "register_composite_operation")


@contextmanager
def registration_helpers_swapped(
    typed_stand_in: Callable[..., Any], composite_stand_in: Callable[..., Any]
) -> Iterator[None]:
    """Bind the stand-ins in every loaded module; at the end, bind the real helpers again."""
    real = {name: getattr(typed_register, name) for name in _HELPER_NAMES}
    stand_ins = {
        "register_typed_operation": typed_stand_in,
        "register_composite_operation": composite_stand_in,
    }
    loaded_at_the_start = list(sys.modules.values())
    bound = _bind(loaded_at_the_start, {real[name]: stand_ins[name] for name in _HELPER_NAMES})
    try:
        yield
    finally:
        for module, name, held in bound:
            setattr(module, name, held)
        seen = {id(module) for module in loaded_at_the_start}
        loaded_since = [module for module in list(sys.modules.values()) if id(module) not in seen]
        for module in loaded_since:
            for name in _HELPER_NAMES:
                if getattr(module, name, None) is stand_ins[name]:
                    setattr(module, name, real[name])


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
