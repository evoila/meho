// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"net/http"
	"strings"
	"testing"
)

// TestRunEnablePrintsTheWaitingRequest: with CUSTOM_POLICY on, an enable
// that switches imported write operations on answers 202, and the command
// prints who approves and the approval request id.
func TestRunEnablePrintsTheWaitingRequest(t *testing.T) {
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/connectors/widgets-rest-1.0/enable": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, http.StatusAccepted, map[string]any{
				"status":              "awaiting_approval",
				"approval_request_id": waitingRequestID,
				"message":             "Switching the imported write operations on waits for approval. An Admin approves it in the web console.",
				"matched_operations":  1,
				"changed_operations":  0,
			})
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)

	cmd, stdout, _ := newIngestStatusTestCmd()
	err := runTransition(cmd, transitionParams{Verb: verbEnable, Action: "enabled"}, transitionOptions{
		ConnectorID:       "widgets-rest-1.0",
		Confirm:           true,
		BackplaneOverride: srv.URL,
	})
	if err != nil {
		t.Fatalf("runTransition: %v", err)
	}
	out := stdout.String()
	for _, want := range []string{
		"not enabled yet",
		"An Admin approves it in the web console.",
		"approval request: " + waitingRequestID,
	} {
		if !strings.Contains(out, want) {
			t.Errorf("output misses %q:\n%s", want, out)
		}
	}
}
