# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The mark for an error whose message MEHO or a connector wrote itself.

This module imports nothing from MEHO, so every package can import it.
"""

__all__ = ["ConnectorOwnMessage"]


class ConnectorOwnMessage:
    """Mark an error whose message MEHO or the connector wrote itself.

    Add it as a base class of an error type when the message is a fixed
    sentence of the connector (for example "the account may not read
    licences"). The message must hold no secret and no text from the vendor
    system. For an operation that sends a secret, the dispatcher then shows
    this message instead of hiding it. Never put vendor text, a value from
    the call, or a secret into such a message.

    Such an error may also set ``answer_facts`` (a dict of plain text or
    true/false facts that MEHO wrote, copied into ``extras``) and
    ``message_in_summary = True`` (the message is added to the ``error``
    text).
    """
