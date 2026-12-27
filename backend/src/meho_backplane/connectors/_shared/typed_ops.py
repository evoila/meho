# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One row type and one registrar for the typed operations of a connector.

A connector with typed (hand-written) operations keeps a tuple of
:class:`TypedOpSpec` rows and passes it to :func:`register_typed_op_specs` at
start-up. A connector may keep its own name for the row type
(``Bind9Op = TypedOpSpec``), so its operation tables read well.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from meho_backplane.operations.attribute_rules import Credential

if TYPE_CHECKING:
    from meho_backplane.connectors.base import Connector
    from meho_backplane.retrieval.embedding import EmbeddingService

__all__ = ["TypedOpSpec", "register_typed_op_specs"]


@dataclass(frozen=True)
class TypedOpSpec:
    """One typed operation, as a connector registers it at start-up.

    Every field except ``handler_attr`` is the keyword argument of the same
    name of
    :func:`~meho_backplane.operations.typed_register.register_typed_operation`.
    ``handler_attr`` names the async method on the connector class that runs
    the operation. The method is looked up on the class, so the stored
    ``module.ClassName.method`` path leads the dispatcher back to it.
    """

    op_id: str
    handler_attr: str
    summary: str
    description: str
    parameter_schema: dict[str, Any]
    response_schema: dict[str, Any] | None
    group_key: str | None
    tags: tuple[str, ...]
    safety_level: Literal["safe", "caution", "dangerous", "destructive"]
    requires_approval: bool
    llm_instructions: dict[str, Any] | None
    #: What a call can do for good: delete, stop or overwrite something, and
    #: whether it gives or takes rights.
    hard_to_undo: Literal["deletes", "stops", "overwrites"] | None = None
    changes_rights: bool | None = None
    #: The facts of what a call does. ``None`` means "not declared".
    effect: Literal["read", "change"] | None = None
    deletes: bool | None = None
    cannot_be_undone: bool | None = None
    runs_caller_code: bool | None = None
    turns_off_safeguard: bool | None = None
    interrupts_service: bool | None = None
    credential: Credential | None = None
    caller_address: bool | None = None
    #: Why the risk level differs from the one the facts give.
    level_reason: str | None = None
    #: Words that help to find the operation. For search only: they grant nothing.
    capability_labels: tuple[str, ...] = ()


async def register_typed_op_specs(
    connector: type[Connector],
    ops: Iterable[TypedOpSpec],
    *,
    when_to_use_by_group: Mapping[str, str],
    embedding_service: EmbeddingService | None = None,
) -> int:
    """Store every row of *ops* in ``endpoint_descriptor`` and return how many there were.

    Safe to run twice: an unchanged operation is not embedded again. All rows
    are checked before the first one is stored, so a wrong row stores nothing.

    Raises:
        AttributeError: *connector* has no method named ``handler_attr``.
        ValueError: ``group_key`` has no text in *when_to_use_by_group*.
    """
    # Imported here: the module loads the embedding model, which connector
    # unit tests should not pay for.
    from meho_backplane.operations.typed_register import register_typed_operation

    bindings = [
        (op, _handler(connector, op), _when_to_use(connector, op, when_to_use_by_group))
        for op in ops
    ]
    for op, handler, when_to_use in bindings:
        await register_typed_operation(
            product=connector.product,
            version=connector.version,
            impl_id=connector.impl_id,
            op_id=op.op_id,
            handler=handler,
            summary=op.summary,
            description=op.description,
            parameter_schema=op.parameter_schema,
            response_schema=op.response_schema,
            group_key=op.group_key,
            when_to_use=when_to_use,
            tags=list(op.tags),
            safety_level=op.safety_level,
            requires_approval=op.requires_approval,
            hard_to_undo=op.hard_to_undo,
            changes_rights=op.changes_rights,
            effect=op.effect,
            deletes=op.deletes,
            cannot_be_undone=op.cannot_be_undone,
            runs_caller_code=op.runs_caller_code,
            turns_off_safeguard=op.turns_off_safeguard,
            interrupts_service=op.interrupts_service,
            credential=op.credential,
            caller_address=op.caller_address,
            level_reason=op.level_reason,
            capability_labels=op.capability_labels,
            llm_instructions=op.llm_instructions,
            embedding_service=embedding_service,
        )
    return len(bindings)


def _handler(connector: type[Connector], op: TypedOpSpec) -> Any:
    handler = getattr(connector, op.handler_attr, None)
    if handler is None:
        raise AttributeError(
            f"{connector.__name__} op {op.op_id!r} declares "
            f"handler_attr={op.handler_attr!r} but the class has no such attribute"
        )
    return handler


def _when_to_use(
    connector: type[Connector], op: TypedOpSpec, when_to_use_by_group: Mapping[str, str]
) -> str | None:
    if op.group_key is None:
        return None
    when_to_use = when_to_use_by_group.get(op.group_key)
    if when_to_use is None:
        raise ValueError(
            f"{connector.__name__} op {op.op_id!r} declares group_key={op.group_key!r} but no "
            f"curated when_to_use exists for that key. Add an entry to the when_to_use map "
            f"the connector registers its ops with."
        )
    return when_to_use
