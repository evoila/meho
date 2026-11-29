// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"fmt"

	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/output"
)

// enableWaiting is the 202 answer of `meho connector enable`: with
// CUSTOM_POLICY on, an enable that switches imported write operations on
// waits until an admin approves it in the web console.
type enableWaiting struct {
	waiting *api.ClassificationRequestResponse
}

func (e *enableWaiting) Error() string { return e.waiting.Message }

// printEnableWaiting prints the request that waits: the backplane's
// sentence that says who approves it, and the approval request id.
func printEnableWaiting(cmd *cobra.Command, connectorID string, e *enableWaiting, jsonOut bool) error {
	if jsonOut {
		return output.PrintJSON(cmd.OutOrStdout(), e.waiting)
	}
	w := cmd.OutOrStdout()
	fmt.Fprintf(w, "%s — not enabled yet\n", connectorID)
	fmt.Fprintf(w, "  %s\n", e.waiting.Message)
	if e.waiting.ApprovalRequestId != nil {
		fmt.Fprintf(w, "  approval request: %s\n", *e.waiting.ApprovalRequestId)
	}
	return nil
}
