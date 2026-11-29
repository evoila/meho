// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/output"
)

// errCodeReadsByVerbRetired is the error code of the refused
// `enable-reads`: MEHO no longer switches on reads by the HTTP verb.
const errCodeReadsByVerbRetired = "reads_by_verb_retired"

// readsByVerbRetired is the refusal text. It is the text the backplane
// sends for the retired route.
const readsByVerbRetired = "MEHO no longer decides by the HTTP verb. Confirm the attributes of the group first (`meho connector confirm-group`)."

// newEnableReadsCmd returns the `meho connector enable-reads` command.
//
// The command refuses on its own and sends no request: an older
// backplane would still switch on the reads. It shows the refusal and
// exits non-zero.
func newEnableReadsCmd() *cobra.Command {
	var (
		confirmFlag       bool
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "enable-reads <connector_id>",
		Short: "Refused: MEHO no longer switches on reads by the HTTP verb",
		Long: "enable-reads is refused: MEHO no longer decides by the HTTP verb.\n" +
			"The command sends no request to the backplane.\n\n" +
			"Confirm the attributes of each group first (`meho connector\n" +
			"confirm-group`), then switch on the connector (`meho connector\n" +
			"enable`) or one operation (`meho connector edit-op --enable`).\n\n" +
			"--confirm and --backplane are accepted and do nothing.",
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, _ []string) error {
			return runEnableReads(cmd, jsonOut)
		},
	}
	cmd.Flags().BoolVar(&confirmFlag, "confirm", false, "accepted and not used")
	cmd.Flags().BoolVar(&jsonOut, "json", false,
		"emit machine-readable JSON to stderr instead of the human text")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "", "accepted and not used")
	return cmd
}

func runEnableReads(cmd *cobra.Command, jsonOut bool) error {
	return output.RenderError(cmd.ErrOrStderr(),
		&output.StructuredError{
			Code:   errCodeReadsByVerbRetired,
			Detail: readsByVerbRetired,
			Exit:   output.ExitUnexpected,
		},
		jsonOut,
	)
}
