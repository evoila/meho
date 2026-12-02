# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The op classes the FreeIPA connector declares for its own operations.

See :mod:`meho_backplane.op_classes`. The broadcast classifier reads these
before its pattern rules.
"""

from meho_backplane.op_classes import declare_op_classes

# freeipa.host.create makes a one-time password that lets a machine join the
# realm. The answer holds only where the password is in Vault, never the
# password. The class means: no grant covers the call (a person approves each
# one), the broadcast shows only a count, and the flight recorder keeps no
# body of the call.
declare_op_classes(credential_mint=("freeipa.host.create",))
