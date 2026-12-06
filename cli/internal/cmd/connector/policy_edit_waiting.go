// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"encoding/json"
	"fmt"
	"net/http"

	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/output"
)

// decodePolicyEditWaiting reads the 202 body of a risk level / approval
// edit or of an override removal. With CUSTOM_POLICY on, the backplane
// answers 202 and the change waits until an admin approves it in the web
// console. Returns nil when the body is not that answer.
func decodePolicyEditWaiting(body []byte) *api.ClassificationRequestResponse {
	var waiting api.ClassificationRequestResponse
	if err := json.Unmarshal(body, &waiting); err != nil || waiting.Status == "" {
		return nil
	}
	return &waiting
}

// printPolicyEditWaiting prints the request that waits: the backplane's
// sentence that says who approves it, and the approval request id.
func printPolicyEditWaiting(
	cmd *cobra.Command, connectorID, opID string, waiting *api.ClassificationRequestResponse, jsonOut bool,
) error {
	return printWaiting(cmd, connectorID+"/"+opID, waiting, jsonOut)
}

// printWaiting prints a change of *label* that waits for approval.
func printWaiting(cmd *cobra.Command, label string, waiting *api.ClassificationRequestResponse, jsonOut bool) error {
	if jsonOut {
		return output.PrintJSON(cmd.OutOrStdout(), waiting)
	}
	w := cmd.OutOrStdout()
	fmt.Fprintf(w, "%s — not changed yet\n", label)
	fmt.Fprintf(w, "  %s\n", waiting.Message)
	if waiting.ApprovalRequestId != nil {
		fmt.Fprintf(w, "  approval request: %s\n", *waiting.ApprovalRequestId)
	}
	return nil
}

// switchOnWaiting is the answer 202 to a switch-on: the backplane switches
// on at once only for a person in the web console, so a switch-on from the
// command line waits until an Admin approves it.
type switchOnWaiting struct {
	waiting *api.ClassificationRequestResponse
}

func (e *switchOnWaiting) Error() string {
	return "the switch-on waits for approval"
}

// switchOnWaitingFrom returns a *switchOnWaiting for a 202 answer that
// carries the waiting body, and nil for any other answer.
func switchOnWaitingFrom(status int, body []byte) error {
	if status != http.StatusAccepted {
		return nil
	}
	if waiting := decodePolicyEditWaiting(body); waiting != nil {
		return &switchOnWaiting{waiting: waiting}
	}
	return nil
}
