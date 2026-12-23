// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"bytes"
	"context"
	"net/http"
	"net/url"
	"strings"
	"testing"

	"github.com/evoila/meho/cli/internal/api"
)

func TestScriptPromptNamesTheServer(t *testing.T) {
	var out bytes.Buffer
	printScriptBlock(&out, "https://prod.example.test", stubID, map[string]interface{}{})
	for _, want := range []string{
		"  Server:           https://prod.example.test\n",
		"`meho approvals show " + stubID + " --backplane https://prod.example.test`",
	} {
		if !strings.Contains(out.String(), want) {
			t.Errorf("the block misses %q:\n%s", want, out.String())
		}
	}
}

// Every approve prompt names the server it sends the decision to.
func TestEveryApprovePromptNamesTheServer(t *testing.T) {
	one := runOneID(t, "approve", shaScriptView(t), "no\n", true)
	if !strings.Contains(one.stderr, "  Server:           http://127.0.0.1:") ||
		!strings.Contains(one.stderr, stubID+" --backplane http://127.0.0.1:") {
		t.Errorf("one id:\n%s", one.stderr)
	}
	views := groupViews(t, []groupRow{{status: "pending"}, {status: "pending"}})
	many := runMany(t, []api.ApprovalRequestView{views[0], views[1]},
		[]string{views[0].Id.String(), views[1].Id.String()}, "no\nno\n", true)
	if strings.Count(many.stderr, "\n  Server:       http://127.0.0.1:") != 2 {
		t.Errorf("several ids:\n%s", many.stderr)
	}
	_, _, stderr, _ := runInOrderWithMock(t, []groupRow{{status: "pending"}}, "no\n", false)
	if strings.Count(stderr, "\n  Server:       http://127.0.0.1:") != 1 {
		t.Errorf("in order:\n%s", stderr)
	}
	runSrv := mockBackplane(t, map[string]mockHandler{
		"GET /api/v1/service-principals/run-approvals/" + runID: func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, http.StatusOK, newRunApproval(t, "pending"))
		},
	})
	defer runSrv.Close()
	storeToken(t, runSrv.URL)
	runCmd := newRunsApproveCmd()
	var runOut, runErr bytes.Buffer
	runCmd.SetIn(strings.NewReader("no\n"))
	runCmd.SetOut(&runOut)
	runCmd.SetErr(&runErr)
	runCmd.SetArgs([]string{runID, "--backplane", runSrv.URL})
	if err := runCmd.ExecuteContext(context.Background()); err != nil {
		t.Fatalf("runs approve: %v\nstderr:\n%s", err, runErr.String())
	}
	if !strings.Contains(runOut.String(), "\n  Server:       "+runSrv.URL+"\n") {
		t.Errorf("runs approve:\n%s", runOut.String())
	}
}

func TestShownServerHidesALogin(t *testing.T) {
	withLogin := (&url.URL{
		Scheme: "https",
		User:   url.UserPassword("jane", "made-up-secret"),
		Host:   "meho.example.test",
	}).String()
	for in, want := range map[string]string{
		"https://meho.example.test:8443/base": "https://meho.example.test:8443/base",
		withLogin:                             "https://meho.example.test",
		"https://bad host\x1b[2J":             "unknown",
		"":                                    "unknown",
		"   ":                                 "unknown",
	} {
		if got := shownServer(in); got != want {
			t.Errorf("%q: got %q, want %q", in, got, want)
		}
	}
}
