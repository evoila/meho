// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"strings"
	"sync"
	"testing"

	"github.com/google/uuid"
	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
)

// One passkey touch for the steps of a change.

const (
	listID    = "55555555-5555-5555-5555-555555555555"
	listNewID = "66666666-6666-6666-6666-666666666666"
	listPath  = "/ui/approvals/lists/" + listID
)

// listServer is a fake MEHO for the list tests. The reads of the list come
// from runs in turn; the last one repeats.
type listServer struct {
	mu       sync.Mutex
	rows     []groupRow
	linkHT   int
	linkBody any
	runs     []any
	runHT    int
	reads    int
	bodies   []api.ApprovalListBody
	decides  []string
	touch    touchServer // records the opened links
}

type listAnswer struct {
	stdout, stderr string
	err            error
	srvURL         string
}

func (s *listServer) routes(t *testing.T) map[string]mockHandler {
	views := groupViews(t, s.rows)
	routes := map[string]mockHandler{
		"GET /api/v1/approvals": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, http.StatusOK, views)
		},
		"POST /api/v1/approvals/lists": func(w http.ResponseWriter, r *http.Request) {
			var body api.ApprovalListBody
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Errorf("list body: %v", err)
			}
			s.mu.Lock()
			s.bodies = append(s.bodies, body)
			s.mu.Unlock()
			writeJSON(t, w, s.linkHT, s.linkBody)
		},
		"GET /api/v1/approvals/lists/" + listID: func(w http.ResponseWriter, _ *http.Request) {
			s.mu.Lock()
			n := min(s.reads, len(s.runs)-1)
			s.reads++
			s.mu.Unlock()
			status := s.runHT
			if status == 0 {
				status = http.StatusOK
			}
			writeJSON(t, w, status, s.runs[n])
		},
	}
	for i := range views {
		v := views[i]
		id := v.Id.String()
		routes["GET /api/v1/approvals/"+id] = func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, http.StatusOK, v)
		}
		routes["POST /api/v1/approvals/"+id+"/decide"] = func(w http.ResponseWriter, _ *http.Request) {
			s.mu.Lock()
			s.decides = append(s.decides, id)
			s.mu.Unlock()
			status := "ok"
			writeJSON(t, w, http.StatusOK, api.DecideResponseBody{ApprovalRequestId: v.Id, Decision: "approved", DispatchStatus: &status})
		}
	}
	return routes
}

func (s *listServer) run(t *testing.T, args []string, stdin string) listAnswer {
	t.Helper()
	srv := mockBackplane(t, s.routes(t))
	t.Cleanup(srv.Close)
	stubSignIn(t)
	fastTouch(t, &s.touch)
	storeToken(t, srv.URL)
	cmd := newApproveCmd()
	var stdout, stderr bytes.Buffer
	cmd.SetOut(&stdout)
	cmd.SetErr(&stderr)
	cmd.SetIn(strings.NewReader(stdin))
	cmd.SetArgs(append(args, "--backplane", srv.URL))
	err := cmd.ExecuteContext(context.Background())
	return listAnswer{stdout.String(), stderr.String(), err, srv.URL}
}

func pendingRows(levels ...string) []groupRow {
	rows := make([]groupRow, 0, len(levels))
	for _, level := range levels {
		rows = append(rows, groupRow{status: "pending", level: level, dispatch: "ok"})
	}
	return rows
}

func listLink(n, destructive, more int) api.ApprovalListLinkView {
	target := "host-one"
	v := api.ApprovalListLinkView{
		ListId: uuid.MustParse(listID), TouchUrl: listPath, MatchCode: touchCode, ExpiresInSeconds: 120,
		ListHash: "abc", WorkRef: inOrderRef, Destructive: destructive, MoreWaiting: more,
		Summary: []api.ApprovalListGroupView{{ConnectorId: "linux", OpId: "op.same", Count: n, RiskLevel: "dangerous", Target: &target}},
	}
	for i := range n {
		v.Lines = append(v.Lines, api.ApprovalListLineView{Position: i + 1, ApprovalRequestId: uuid.MustParse(inOrderID(i + 1)), OpId: "op.same", RiskLevel: "dangerous"})
	}
	return v
}

// listRunOf is the list in state; statuses are those of the requests ids.
// An approved request ran OK.
func listRunOf(state string, stoppedAt int, detail string, ids []int, statuses ...string) api.ApprovalListRunView {
	v := api.ApprovalListRunView{ListId: uuid.MustParse(listID), State: api.ApprovalListRunViewState(state)}
	if stoppedAt > 0 {
		v.StoppedAt, v.Detail = &stoppedAt, &detail
	}
	for i, n := range ids {
		line := api.ApprovalListStepView{Position: i + 1, ApprovalRequestId: uuid.MustParse(inOrderID(n)), OpId: "op.same", Status: statuses[i]}
		if statuses[i] == "approved" {
			ranOK := string(api.ApprovalResultStateExecuted)
			line.ResultState = &ranOK
		}
		v.Lines = append(v.Lines, line)
	}
	return v
}

var inOrderArgs = []string{"--filter-work-ref", inOrderRef, "--in-order"}

func TestListOneTouchApprovesTheWholeChange(t *testing.T) {
	s := &listServer{
		rows: pendingRows("dangerous", "caution"), linkHT: http.StatusOK, linkBody: listLink(2, 0, 0),
		runs: []any{
			listRunOf("waiting", 0, "", []int{1, 2}, "pending", "pending"),
			listRunOf("running", 0, "", []int{1, 2}, "approved", "pending"),
			listRunOf("done", 0, "", []int{1, 2}, "approved", "approved"),
		},
	}
	got := s.run(t, inOrderArgs, "")
	if got.err != nil {
		t.Fatalf("approve: %v\n%s", got.err, got.stderr)
	}
	if len(s.decides) != 0 {
		t.Fatalf("decides %v, want none: the touch approves", s.decides)
	}
	if len(s.bodies) != 1 || s.bodies[0].WorkRef == nil || *s.bodies[0].WorkRef != inOrderRef || s.bodies[0].Ids != nil {
		t.Fatalf("list bodies %+v", s.bodies)
	}
	for _, want := range []string{"2 step(s) for one passkey touch", "2 x op.same on host-one (dangerous)", "K   7   P   Q   2   X", got.srvURL + listPath, "▀"} {
		if !strings.Contains(got.stderr, want) {
			t.Errorf("stderr misses %q:\n%s", want, got.stderr)
		}
	}
	if len(s.touch.opened) != 1 || s.touch.opened[0] != got.srvURL+listPath {
		t.Errorf("opened %v", s.touch.opened)
	}
	for _, want := range []string{"step 1/2  approved", "step 2/2  approved", "Done: approved 2 step(s)"} {
		if !strings.Contains(got.stdout, want) {
			t.Errorf("stdout misses %q:\n%s", want, got.stdout)
		}
	}
}

func TestListStopsAndSaysWhichStepsStillWait(t *testing.T) {
	s := &listServer{
		rows: pendingRows("dangerous", "dangerous", "dangerous"), linkHT: http.StatusOK, linkBody: listLink(3, 0, 0),
		runs: []any{listRunOf("stopped", 2, "it did not end OK", []int{1, 2, 3}, "approved", "approved", "pending")},
	}
	got := s.run(t, append(inOrderArgs, "--json"), "")
	if got.err == nil {
		t.Fatal("want an error: the list stopped")
	}
	var res inOrderResult
	if err := json.Unmarshal([]byte(got.stdout), &res); err != nil {
		t.Fatalf("stdout is not JSON: %v\n%s", err, got.stdout)
	}
	if res.Completed || res.StoppedAt != 2 || len(res.Steps) != 3 {
		t.Fatalf("result %+v", res)
	}
	for i, want := range []string{stepApproved, stepStopped, stepNotRun} {
		if res.Steps[i].Outcome != want {
			t.Errorf("step %d outcome %q, want %q", i+1, res.Steps[i].Outcome, want)
		}
	}
}

// The state of the list alone never makes a step "ran OK".
func TestListStepIsOKOnlyWithAResultThatSaysSo(t *testing.T) {
	result := func(s string) *string { return &s }
	cases := []struct {
		name, state, status string
		result              *string
		wantDetail          string
	}{
		{"no result", "done", "approved", nil, "does not say that it ran OK"},
		{"failed", "done", "approved", result("failed"), "(run: FAILED)"},
		{"uncertain", "done", "approved", result("uncertain"), "(run: UNCERTAIN)"},
		{"started", "done", "approved", result("started"), "(run: started)"},
		{"not started", "done", "approved", result("not_started"), "(run: not-run)"},
		{"unknown result", "done", "approved", result("sl\x1b[2Jeeping"), "does not say that it ran OK"},
		{"empty result", "done", "approved", result(""), "does not say that it ran OK"},
		{"still pending", "done", "pending", nil, "it still waits"},
		{"pending with a good result", "done", "pending", result("executed"), "it still waits"},
		{"rejected", "done", "rejected", nil, "it is rejected"},
		{"failed in a stopped list", "stopped", "approved", result("failed"), "(run: FAILED)"},
	}
	for _, tc := range cases {
		for name, args := range map[string][]string{"in order": inOrderArgs, "ids": {inOrderID(1), inOrderID(2)}} {
			t.Run(tc.name+"/"+name, func(t *testing.T) {
				run := listRunOf(tc.state, 0, "", []int{1, 2}, "approved", tc.status)
				run.Lines[1].ResultState = tc.result
				s := &listServer{
					rows: pendingRows("dangerous", "dangerous"), linkHT: http.StatusOK, linkBody: listLink(2, 0, 0),
					runs: []any{run},
				}
				got := s.run(t, args, "")
				if got.err == nil {
					t.Fatalf("want an error\n%s", got.stdout)
				}
				if !strings.Contains(got.stdout, tc.wantDetail) {
					t.Errorf("stdout misses %q:\n%s", tc.wantDetail, got.stdout)
				}
				if strings.Count(got.stdout, "; ran OK") > 1 || strings.Contains(got.stdout, "Done:") {
					t.Errorf("the second step reads as OK:\n%s", got.stdout)
				}
				if strings.Contains(got.stdout+got.stderr, "\x1b") {
					t.Error("a control character reached the terminal")
				}
			})
		}
	}
}

func TestListStepTakenOutOnThePageStillWaits(t *testing.T) {
	changed := listRunOf("done", 0, "", []int{2}, "approved")
	changed.ListId = uuid.MustParse(listNewID)
	s := &listServer{
		rows: pendingRows("dangerous", "dangerous"), linkHT: http.StatusOK, linkBody: listLink(2, 0, 0),
		runs: []any{changed},
	}
	got := s.run(t, inOrderArgs, "")
	if got.err == nil || !strings.Contains(got.stderr, "1 request(s) were not in the list and still wait") {
		t.Fatalf("err %v\n%s", got.err, got.stderr)
	}
	if !strings.Contains(got.stdout, "step 1/2  not_run") || !strings.Contains(got.stdout, "step 2/2  approved") {
		t.Errorf("stdout:\n%s", got.stdout)
	}
}

func TestListLinkThatEndsExitsNonZero(t *testing.T) {
	s := &listServer{
		rows: pendingRows("dangerous", "destructive"), linkHT: http.StatusOK, linkBody: listLink(2, 1, 0),
		runs: []any{listRunOf("ended", 0, "", []int{1, 2}, "pending", "pending")},
	}
	got := s.run(t, []string{inOrderID(1), inOrderID(2)}, "")
	if got.err == nil || !strings.Contains(got.stderr, "The touch link ended") {
		t.Fatalf("err %v\n%s", got.err, got.stderr)
	}
	if !strings.Contains(got.stderr, "WARNING: 1 of them delete something. Approve this list on your phone") {
		t.Errorf("stderr misses the warning:\n%s", got.stderr)
	}
	if !strings.Contains(got.stdout, "Approved 0 of 2") {
		t.Errorf("stdout:\n%s", got.stdout)
	}
	if len(s.decides) != 0 {
		t.Errorf("decides %v, want none", s.decides)
	}
}

func TestListOfSeveralIDs(t *testing.T) {
	s := &listServer{
		rows: pendingRows("dangerous", "dangerous"), linkHT: http.StatusOK, linkBody: listLink(2, 0, 0),
		runs: []any{listRunOf("done", 0, "", []int{1, 2}, "approved", "approved")},
	}
	got := s.run(t, []string{inOrderID(1), inOrderID(2)}, "")
	if got.err != nil || !strings.Contains(got.stdout, "Approved 2 of 2 request(s).") {
		t.Fatalf("err %v\n%s%s", got.err, got.stdout, got.stderr)
	}
	if len(s.bodies) != 1 || s.bodies[0].Ids == nil || len(*s.bodies[0].Ids) != 2 || s.bodies[0].WorkRef != nil {
		t.Errorf("list bodies %+v", s.bodies)
	}
}

func TestListRefusedGoesOnOneByOne(t *testing.T) {
	refusal := func(code string) any {
		return map[string]any{"detail": map[string]any{
			"detail": code, "message": "1 step cannot be in a list.",
			"left_out": []map[string]string{{"approval_request_id": inOrderID(2), "op_id": "op.step2", "why": "It changes\x1b[2J rights."}},
		}}
	}
	cases := []struct {
		name     string
		status   int
		body     any
		wantText string
	}{
		{"refused", http.StatusConflict, refusal("list_refused"), "op.step2: It changes"},
		{"no touch needed", http.StatusConflict, refusal("touch_not_required"), ""},
		{"a MEHO without the route", http.StatusMethodNotAllowed, map[string]string{"detail": "Method Not Allowed"}, ""},
		{"an unknown request", http.StatusNotFound, map[string]string{"detail": "approval_request_not_found"}, ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			s := &listServer{rows: pendingRows("dangerous", "dangerous"), linkHT: tc.status, linkBody: tc.body}
			got := s.run(t, inOrderArgs, yesAll)
			if got.err != nil || len(s.decides) != 2 {
				t.Fatalf("err %v, decides %v\n%s", got.err, s.decides, got.stderr)
			}
			if tc.wantText != "" && !strings.Contains(got.stderr, tc.wantText) {
				t.Errorf("stderr misses %q:\n%s", tc.wantText, got.stderr)
			}
			if tc.wantText == "" && strings.Contains(got.stderr, "No list for one touch") {
				t.Errorf("stderr:\n%s", got.stderr)
			}
			if strings.Contains(got.stderr, "\x1b") {
				t.Error("a control character reached the terminal")
			}
		})
	}
}

func TestListBadAnswersApproveNothing(t *testing.T) {
	foreign := listLink(2, 0, 0)
	foreign.TouchUrl = "https://elsewhere.example/ui/approvals/lists/" + listID
	empty := listLink(0, 0, 0)
	cases := []struct {
		name   string
		status int
		body   any
	}{
		{"server error", http.StatusInternalServerError, map[string]string{"detail": "audit_write_failed"}},
		{"cannot check", http.StatusServiceUnavailable, map[string]string{"detail": "try again"}},
		{"too many", http.StatusTooManyRequests, map[string]string{"detail": "wait"}},
		{"forbidden", http.StatusForbidden, map[string]string{"detail": "no"}},
		{"conflict without a reason", http.StatusConflict, map[string]string{"detail": "x"}},
		{"link to another server", http.StatusOK, foreign},
		{"no steps", http.StatusOK, empty},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			s := &listServer{rows: pendingRows("dangerous", "dangerous"), linkHT: tc.status, linkBody: tc.body}
			got := s.run(t, inOrderArgs, yesAll)
			if got.err == nil {
				t.Fatalf("want an error\n%s", got.stdout)
			}
			if len(s.decides) != 0 || len(s.touch.opened) != 0 {
				t.Errorf("decides %v, opened %v; want none", s.decides, s.touch.opened)
			}
		})
	}
}

func TestListStateThatCannotBeReadIsAnError(t *testing.T) {
	odd := listRunOf("sleeping", 0, "", []int{1, 2}, "pending", "pending")
	for name, s := range map[string]*listServer{
		"unknown list":  {runHT: http.StatusNotFound, runs: []any{map[string]string{"detail": listNotFound}}},
		"missing step":  {runHT: http.StatusConflict, runs: []any{map[string]any{"detail": map[string]string{"detail": "list_step_missing"}}}},
		"server error":  {runHT: http.StatusInternalServerError, runs: []any{map[string]string{"detail": "x"}}},
		"unknown state": {runs: []any{odd}},
	} {
		t.Run(name, func(t *testing.T) {
			s.rows, s.linkHT, s.linkBody = pendingRows("dangerous", "dangerous"), http.StatusOK, listLink(2, 0, 0)
			got := s.run(t, inOrderArgs, "")
			if got.err == nil || strings.Contains(got.stdout, "Done") {
				t.Fatalf("err %v\n%s", got.err, got.stdout)
			}
			if s.reads != maxWaitFailures {
				t.Errorf("reads %d, want %d", s.reads, maxWaitFailures)
			}
		})
	}
}

func TestListExclude(t *testing.T) {
	s := &listServer{
		rows: pendingRows("dangerous", "dangerous", "dangerous"), linkHT: http.StatusOK, linkBody: listLink(2, 0, 0),
		runs: []any{listRunOf("done", 0, "", []int{1, 3}, "approved", "approved")},
	}
	got := s.run(t, append(inOrderArgs, "--exclude", inOrderID(2)), "")
	if got.err != nil {
		t.Fatalf("%v\n%s", got.err, got.stderr)
	}
	if len(s.bodies) != 1 || s.bodies[0].Exclude == nil || (*s.bodies[0].Exclude)[0].String() != inOrderID(2) {
		t.Fatalf("list bodies %+v", s.bodies)
	}

	// Without a list the excluded request is not approved either.
	s = &listServer{rows: pendingRows("dangerous", "dangerous"), linkHT: http.StatusMethodNotAllowed, linkBody: ""}
	got = s.run(t, append(inOrderArgs, "--exclude", inOrderID(2)), yesAll)
	if got.err != nil || len(s.decides) != 1 || s.decides[0] != inOrderID(1) {
		t.Fatalf("err %v, decides %v", got.err, s.decides)
	}

	for name, ids := range map[string][]string{
		"unknown": {inOrderID(9)}, "not an id": {"x"}, "all": {inOrderID(1), inOrderID(2)},
	} {
		s = &listServer{rows: pendingRows("dangerous", "dangerous"), linkHT: http.StatusOK, linkBody: listLink(2, 0, 0)}
		got = s.run(t, append(inOrderArgs, "--exclude", strings.Join(ids, ",")), yesAll)
		if got.err == nil || len(s.decides) != 0 || len(s.bodies) != 0 {
			t.Errorf("%s: err %v, decides %v, bodies %v", name, got.err, s.decides, s.bodies)
		}
	}
}

func TestListIsNotAskedForWhenItCannotFit(t *testing.T) {
	failed := groupRow{status: "approved", level: "dangerous", result: api.ApprovalResultStateFailed}
	for name, rows := range map[string][]groupRow{
		"one step":              pendingRows("dangerous"),
		"no dangerous step":     pendingRows("safe", "caution"),
		"an older step failed":  append([]groupRow{failed}, pendingRows("dangerous", "dangerous")...),
		"an older step refused": append([]groupRow{{status: "rejected", level: "caution"}}, pendingRows("dangerous", "dangerous")...),
	} {
		t.Run(name, func(t *testing.T) {
			s := &listServer{rows: rows, linkHT: http.StatusOK, linkBody: listLink(2, 0, 0)}
			_ = s.run(t, inOrderArgs, "")
			if len(s.bodies) != 0 {
				t.Errorf("asked for a list: %+v", s.bodies)
			}
		})
	}
}

func TestListWaitStopsOnCtrlC(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	cmd := &cobra.Command{}
	if _, err := waitForList(ctx, nil, cmd.ErrOrStderr(), uuid.MustParse(listID)); err == nil {
		t.Fatal("want the error of the cancelled context")
	}
}
