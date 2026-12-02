# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The op classes the Harbor connector declares for its own operations.

See :mod:`meho_backplane.op_classes`. The broadcast classifier reads these
before its pattern rules.
"""

from meho_backplane.op_classes import declare_op_classes, declare_per_call_approval

declare_op_classes(
    # Harbor's answer to a robot create holds the new robot secret; MEHO
    # stores it in Vault and answers with the place. Declared before the
    # ``.create`` suffix would make it plain ``write``, so the broadcast
    # collapses to aggregate-only and the secret never reaches the SSE
    # stream or a Slack mirror channel.
    credential_mint=("harbor.robot.create",),
)

# The create makes a new login and writes it to the Vault place the caller
# names. So a person approves each call: no standing grant or run approval
# covers it.
declare_per_call_approval(("harbor.robot.create",))
