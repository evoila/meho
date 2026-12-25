# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The op classes the Windows Server connector declares for its own operations.

See :mod:`meho_backplane.op_classes`. The broadcast classifier reads these
before its pattern rules.
"""

from meho_backplane.op_classes import declare_card_reads_no_secret_ref, declare_op_classes

declare_op_classes(
    # Sets the recovery password of a new forest. The password comes from the
    # secret store at run time; params carry only the reference to it. The
    # class keeps that off the feed and stores the approval input encrypted.
    credential_write=("winsrv.forest.create",),
)

# The approval card reads the server, never the named secret, so the card stays
# (meho_backplane.operations.secret_ref).
declare_card_reads_no_secret_ref(("winsrv.forest.create",))
