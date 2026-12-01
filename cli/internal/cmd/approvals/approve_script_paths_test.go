// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/google/uuid"
	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/auth"
)

const secondID = "22222222-2222-2222-2222-222222222222"

// manyRun is the result of one `meho approvals approve <id> <id> ...` run.
type manyRun struct {
	stdout, stderr string
	err            error
	decided        []string
}

// runMany runs the several-ids approve against a mocked MEHO that serves
// views. stdin is what the person types; terminal says whether the input
// counts as a terminal.
func runMany(t *testing.T, views []api.ApprovalRequestView, ids []string, stdin string, terminal bool) manyRun {
	t.Helper()
	return runManyWithRoutes(t, views, nil, ids, stdin, terminal)
}

// runManyWithRoutes is runMany with routes that replace the mocked ones,
// for example a detail read that fails.
func runManyWithRoutes(t *testing.T, views []api.ApprovalRequestView, override map[string]mockHandler, ids []string, stdin string, terminal bool) manyRun {
	t.Helper()
	return runManyFrom(t, views, override, ids, strings.NewReader(stdin), terminal, false)
}

// runManyFrom is runManyWithRoutes with any input reader and a --json switch.
func runManyFrom(t *testing.T, views []api.ApprovalRequestView, override map[string]mockHandler, ids []string, stdin io.Reader, terminal, jsonOut bool) manyRun {
	t.Helper()
	var run manyRun
	old := inputIsTerminal
	inputIsTerminal = func(io.Reader) bool { return terminal }
	t.Cleanup(func() { inputIsTerminal = old })
	routes := map[string]mockHandler{}
	for i := range views {
		v := views[i]
		id := v.Id.String()
		routes["GET /api/v1/approvals/"+id] = func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, http.StatusOK, v)
		}
		routes["POST /api/v1/approvals/"+id+"/decide"] = func(w http.ResponseWriter, _ *http.Request) {
			run.decided = append(run.decided, id)
			writeJSON(t, w, http.StatusOK, api.DecideResponseBody{ApprovalRequestId: v.Id, Decision: "approved"})
		}
	}
	for k, h := range override {
		routes[k] = h
	}
	srv := mockBackplane(t, routes)
	t.Cleanup(srv.Close)
	stubSignIn(t)
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	store, err := auth.NewTokenStore()
	if err != nil {
		t.Fatalf("NewTokenStore: %v", err)
	}
	service, user := auth.KeyForBackplane(srv.URL)
	if err := store.Save(service, user, auth.StoredToken{AccessToken: "test-bearer", BackplaneURL: srv.URL}); err != nil {
		t.Fatalf("store.Save: %v", err)
	}
	cmd := &cobra.Command{Use: "approve"}
	var stdout, stderr bytes.Buffer
	cmd.SetOut(&stdout)
	cmd.SetErr(&stderr)
	cmd.SetIn(stdin)
	cmd.SetContext(context.Background())
	run.err = runApproveMany(cmd, ids, "", jsonOut, srv.URL)
	run.stdout, run.stderr = stdout.String(), stderr.String()
	return run
}

// twoScriptViews returns two pending requests that run a script whose
// SHA-256 is testScriptSHA.
func twoScriptViews(t *testing.T) []api.ApprovalRequestView {
	first, second := shaScriptView(t), shaScriptView(t)
	second.Id = uuid.MustParse(secondID)
	return []api.ApprovalRequestView{first, second}
}

func TestSeveralIDsApproveWithoutAScriptStillTakesYesOnAPipe(t *testing.T) {
	plain := newApprovalView(t, "pending", "")
	second := newApprovalView(t, "pending", "")
	second.Id = uuid.MustParse(secondID)
	run := runMany(t, []api.ApprovalRequestView{plain, second}, []string{stubID, secondID}, "yes\nyes\n", false)
	if run.err != nil || len(run.decided) != 2 {
		t.Fatalf("err = %v, decided = %v; want both approved", run.err, run.decided)
	}
}

func TestSeveralIDsApproveRefusesTheSameIDTwice(t *testing.T) {
	run := runMany(t, twoScriptViews(t), []string{stubID, secondID, strings.ToUpper(stubID)}, strings.Repeat(testScriptSHA+"\n", 3), false)
	assertExitCode(t, run.err, 1)
	if len(run.decided) != 0 {
		t.Fatalf("decided = %v; want nothing approved", run.decided)
	}
	if !strings.Contains(run.stderr, "is given twice") || strings.Contains(run.stderr, "Type yes") {
		t.Errorf("stderr:\n%s", run.stderr)
	}
}
