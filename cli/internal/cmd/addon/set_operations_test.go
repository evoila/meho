// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package addon

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"github.com/evoila/meho/cli/internal/api"
)

const (
	setOperationsRoute = "PUT /api/v1/addons/pairings/automation/operations-access"
	stubApprovalID     = "33333333-3333-3333-3333-333333333333"
)

// waitsForApproval answers like the server and keeps the body it got.
func waitsForApproval(t *testing.T, seen *map[string]any) mockHandler {
	return func(w http.ResponseWriter, r *http.Request) {
		*seen = readJSONBody[map[string]any](t, r)
		writeJSON(t, w, http.StatusAccepted, api.WriteAwaitingApproval{
			Status: "awaiting_approval", OpId: "addon.set_operations",
			ApprovalRequestId: mustUUID(t, stubApprovalID), Message: "waits",
		})
	}
}

// runSetOperationsArgs runs the real command with args and returns its output.
func runSetOperationsArgs(t *testing.T, args ...string) (string, *bytes.Buffer, error) {
	t.Helper()
	cmd := newSetOperationsCmd()
	stdout, stderr := &bytes.Buffer{}, &bytes.Buffer{}
	cmd.SetOut(stdout)
	cmd.SetErr(stderr)
	cmd.SetArgs(args)
	err := cmd.ExecuteContext(context.Background())
	return stdout.String(), stderr, err
}

func TestSetOperationsSendsTheChoiceAndPrintsTheApprovalID(t *testing.T) {
	for flag, want := range map[string]bool{"--on": true, "--off": false} {
		t.Run(flag, func(t *testing.T) {
			var seen map[string]any
			srv := mockBackplane(t, map[string]mockHandler{setOperationsRoute: waitsForApproval(t, &seen)})
			defer srv.Close()
			primeConfig(t, srv)

			out, stderr, err := runSetOperationsArgs(t, "automation", flag)
			if err != nil {
				t.Fatalf("set-operations %s: %v; stderr %q", flag, err, stderr.String())
			}
			if len(seen) != 1 || seen["operations_access"] != want {
				t.Errorf("body: got %v; want only operations_access %v", seen, want)
			}
			for _, text := range []string{"status=awaiting_approval", stubApprovalID, adminApprovesNote} {
				if !strings.Contains(out, text) {
					t.Errorf("stdout misses %q in:\n%s", text, out)
				}
			}
		})
	}
}

func TestSetOperationsJSONIsTheAnswerOnly(t *testing.T) {
	var seen map[string]any
	srv := mockBackplane(t, map[string]mockHandler{setOperationsRoute: waitsForApproval(t, &seen)})
	defer srv.Close()
	primeConfig(t, srv)
	out, _, err := runSetOperationsArgs(t, "automation", "--on", "--json")
	if err != nil {
		t.Fatalf("set-operations --json: %v", err)
	}
	var answer map[string]any
	if err := json.Unmarshal([]byte(out), &answer); err != nil {
		t.Fatalf("stdout is not one JSON object: %v\n%s", err, out)
	}
	if answer["approval_request_id"] != stubApprovalID {
		t.Errorf("approval_request_id: got %v", answer["approval_request_id"])
	}
}

// A wrong command line ends before any request: the mock has no route.
func TestSetOperationsNeedsExactlyOneChoiceAndASafeName(t *testing.T) {
	srv := mockBackplane(t, nil)
	defer srv.Close()
	primeConfig(t, srv)
	for _, args := range [][]string{
		{"automation"},
		{"automation", "--on", "--off"},
		{"automation", "--on=false"},
		{"", "--on"},
		{".", "--on"},
		{"..", "--on"},
		{"a/b", "--on"},
	} {
		_, stderr, err := runSetOperationsArgs(t, append(args, "--json")...)
		assertRenderedErrorCode(t, stderr, err, "usage_error", "")
	}
}

func TestSetOperationsErrors(t *testing.T) {
	for _, tc := range []struct {
		name     string
		handler  mockHandler
		wantCode string
		wantText string
	}{
		{"not admin", writeDetail(http.StatusForbidden, "insufficient_role"), "insufficient_role", setOperationsRoleAdvice},
		{"not paired", writeDetail(http.StatusNotFound, "addon_not_paired"), "unexpected_response", "no add-on named"},
		{"no approval id", func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusAccepted)
			_, _ = w.Write([]byte(`{}`))
		}, "unexpected_response", "no approval request id"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := mockBackplane(t, map[string]mockHandler{setOperationsRoute: tc.handler})
			defer srv.Close()
			primeConfig(t, srv)
			out, stderr, err := runSetOperationsArgs(t, "automation", "--on", "--json")
			assertRenderedErrorCode(t, stderr, err, tc.wantCode, tc.wantText)
			if out != "" {
				t.Errorf("stdout must be empty on an error; got %q", out)
			}
		})
	}
}

func TestLoginSubOfAnOldPairingIsNotStored(t *testing.T) {
	entry := newPairingRead(t, "automation", nil)
	entry.ServiceAccountSub = nil
	out := &bytes.Buffer{}
	printPairingFields(out, &entry)
	if !strings.Contains(out.String(), "service_account_sub:          not stored") {
		t.Errorf("stdout: got\n%s", out.String())
	}
}
