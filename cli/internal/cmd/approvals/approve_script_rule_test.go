// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"bufio"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/google/uuid"

	"github.com/evoila/meho/cli/internal/api"
)

// The tests in this file check that a script request is approved only
// with one id: several ids and --in-order never ask about it and never
// send a decision for it. They also check that a read which does not give
// the asked request sends no decision, and that every result is printed.

const thirdID = "33333333-3333-3333-3333-333333333333"

func plainView(t *testing.T, id string) api.ApprovalRequestView {
	v := newApprovalView(t, "pending", "")
	v.Id = uuid.MustParse(id)
	return v
}

// opScriptView is a script request known only by its operation: MEHO sent
// no preview.
func opScriptView(t *testing.T, id string) api.ApprovalRequestView {
	v := plainView(t, id)
	v.OpId = scriptOpID
	return v
}

// previewScriptView is a script request known by its preview.
func previewScriptView(t *testing.T, id string) api.ApprovalRequestView {
	v := shaScriptView(t)
	v.Id = uuid.MustParse(id)
	return v
}

type manyJSONResult struct {
	ID      string `json:"id"`
	Outcome string `json:"outcome"`
	Detail  string `json:"detail"`
}

func manyJSON(t *testing.T, stdout string) []manyJSONResult {
	t.Helper()
	var results []manyJSONResult
	if err := json.Unmarshal([]byte(stdout), &results); err != nil {
		t.Fatalf("stdout is not JSON: %v\n%s", err, stdout)
	}
	return results
}

func setTerminal(t *testing.T, terminal bool) {
	t.Helper()
	old := inputIsTerminal
	inputIsTerminal = func(io.Reader) bool { return terminal }
	t.Cleanup(func() { inputIsTerminal = old })
}

func TestScriptRequestIsDecidedByTheOperationOrTheScriptPreview(t *testing.T) {
	plain := newApprovalView(t, "pending", "")
	if _, isScript := scriptRequest(&plain); isScript {
		t.Error("a request without a script counts as a script")
	}
	byOp := newApprovalView(t, "pending", "")
	byOp.OpId = scriptOpID
	if preview, isScript := scriptRequest(&byOp); !isScript || preview != nil {
		t.Errorf("linux.script.run without a preview: isScript = %v, preview = %v", isScript, preview)
	}
	asRoot := newApprovalView(t, "pending", "")
	asRoot.OpId = rootScriptOpID
	if preview, isScript := scriptRequest(&asRoot); !isScript || preview != nil {
		t.Errorf("linux.script.run_as_root without a preview: isScript = %v, preview = %v", isScript, preview)
	}
	nearMiss := newApprovalView(t, "pending", "")
	nearMiss.OpId = "linux.script.run_as"
	if _, isScript := scriptRequest(&nearMiss); isScript {
		t.Error("an operation id that only starts like a script run counts as a script")
	}
	byPreview := shaScriptView(t)
	byPreview.OpId = "other.op"
	if preview, isScript := scriptRequest(&byPreview); !isScript || preview == nil {
		t.Errorf("a script preview on another operation: isScript = %v, preview = %v", isScript, preview)
	}
}

// At a terminal a script request gets no question: it is skipped and the
// run goes on with the other ids.
func TestSeveralIDsApproveFromATerminalSkipsAScriptAndGoesOn(t *testing.T) {
	for name, script := range map[string]func(*testing.T, string) api.ApprovalRequestView{
		"by operation": opScriptView,
		"by preview":   previewScriptView,
	} {
		t.Run(name, func(t *testing.T) {
			views := []api.ApprovalRequestView{script(t, stubID), plainView(t, secondID)}
			run := runMany(t, views, []string{stubID, secondID}, "yes\n", true)
			if run.err != nil {
				t.Fatalf("err = %v\nstderr:\n%s", run.err, run.stderr)
			}
			if len(run.decided) != 1 || run.decided[0] != secondID {
				t.Fatalf("decided = %v; want only request 2", run.decided)
			}
			if !strings.Contains(run.stdout, onItsOwn(stubID)) {
				t.Errorf("stdout misses the sentence:\n%s", run.stdout)
			}
			if strings.Contains(run.stderr, "SHA-256, to approve") || strings.Contains(run.stderr, "Request 1 of 2") {
				t.Errorf("asked about the script request:\n%s", run.stderr)
			}
			if !strings.Contains(run.stdout, "Approved 1 of 2 request(s).") {
				t.Errorf("stdout:\n%s", run.stdout)
			}
		})
	}
}

// When the answers do not come from a terminal, a script request stops
// the run: no answer meant for one request reaches another.
func TestSeveralIDsApproveFromAPipeStopsAtAScript(t *testing.T) {
	for name, script := range map[string]func(*testing.T, string) api.ApprovalRequestView{
		"by operation": opScriptView,
		"by preview":   previewScriptView,
	} {
		t.Run(name, func(t *testing.T) {
			views := []api.ApprovalRequestView{script(t, stubID), plainView(t, secondID), plainView(t, thirdID)}
			run := runMany(t, views, []string{stubID, secondID, thirdID}, "yes\nyes\nno\n", false)
			if run.err == nil {
				t.Error("want an error")
			}
			if len(run.decided) != 0 {
				t.Fatalf("decided = %v; want no decision", run.decided)
			}
			if !strings.Contains(run.stdout, manyPipeStop(onItsOwn(stubID), 2)) {
				t.Errorf("stdout misses the stop sentence:\n%s", run.stdout)
			}
			if strings.Contains(run.stderr, "Type yes") {
				t.Errorf("asked after the script request:\n%s", run.stderr)
			}
			if !strings.Contains(run.stdout, "Approved 0 of 1 request(s).") {
				t.Errorf("stdout:\n%s", run.stdout)
			}
		})
	}
	t.Run("after an approved request, with --json", func(t *testing.T) {
		views := []api.ApprovalRequestView{plainView(t, stubID), previewScriptView(t, secondID), plainView(t, thirdID)}
		run := runManyFrom(t, views, nil, []string{stubID, secondID, thirdID}, strings.NewReader("yes\nyes\n"), false, true)
		if run.err == nil {
			t.Error("want an error")
		}
		if len(run.decided) != 1 || run.decided[0] != stubID {
			t.Fatalf("decided = %v; want only request 1", run.decided)
		}
		results := manyJSON(t, run.stdout)
		if len(results) != 2 || results[0].Outcome != manyApproved || results[1].ID != secondID ||
			results[1].Outcome != manySkipped || results[1].Detail != manyPipeStop(onItsOwn(secondID), 1) {
			t.Errorf("results = %+v; want request 1 approved and request 2 stopped", results)
		}
	})
}

// With answers from a pipe, any request the run cannot ask stops it: an
// expired script request sends nothing, also not for the pending requests
// after it.
func TestSeveralIDsApproveFromAPipeStopsAtAnExpiredScript(t *testing.T) {
	expired := previewScriptView(t, stubID)
	expired.Status = api.ApprovalRequestStatusExpired
	views := []api.ApprovalRequestView{expired, plainView(t, secondID), plainView(t, thirdID)}
	run := runMany(t, views, []string{stubID, secondID, thirdID}, testScriptSHA+"\nyes\nno\n", false)
	if run.err == nil {
		t.Error("want an error")
	}
	if len(run.decided) != 0 {
		t.Fatalf("decided = %v; want no decision", run.decided)
	}
	if !strings.Contains(run.stdout, manyPipeStop("it is expired, not pending", 2)) {
		t.Errorf("stdout misses the stop sentence:\n%s", run.stdout)
	}
	if strings.Contains(run.stderr, "Type yes") {
		t.Errorf("asked after the expired request:\n%s", run.stderr)
	}
}

// With answers from a pipe, a request in the middle that is already
// approved stops the run; the results so far are printed.
func TestSeveralIDsApproveFromAPipeStopsAtARequestThatIsNotPending(t *testing.T) {
	approved := plainView(t, secondID)
	approved.Status = api.ApprovalRequestStatusApproved
	views := []api.ApprovalRequestView{plainView(t, stubID), approved, plainView(t, thirdID)}
	run := runManyFrom(t, views, nil, []string{stubID, secondID, thirdID}, strings.NewReader("yes\nyes\n"), false, true)
	if run.err == nil {
		t.Error("want an error")
	}
	if len(run.decided) != 1 || run.decided[0] != stubID {
		t.Fatalf("decided = %v; want only request 1", run.decided)
	}
	results := manyJSON(t, run.stdout)
	if len(results) != 2 || results[0].Outcome != manyApproved || results[1].ID != secondID ||
		results[1].Outcome != manySkipped || results[1].Detail != manyPipeStop("it is approved, not pending", 1) {
		t.Errorf("results = %+v; want request 1 approved and request 2 stopped", results)
	}
}

// At a terminal a request that is not pending is skipped and the run goes
// on with the other ids.
func TestSeveralIDsApproveFromATerminalSkipsARequestThatIsNotPending(t *testing.T) {
	expired := plainView(t, stubID)
	expired.Status = api.ApprovalRequestStatusExpired
	views := []api.ApprovalRequestView{expired, plainView(t, secondID)}
	run := runMany(t, views, []string{stubID, secondID}, "yes\n", true)
	if run.err != nil {
		t.Fatalf("err = %v\nstderr:\n%s", run.err, run.stderr)
	}
	if len(run.decided) != 1 || run.decided[0] != secondID {
		t.Fatalf("decided = %v; want only request 2", run.decided)
	}
	if !strings.Contains(run.stdout, "skipped: it is expired, not pending") ||
		!strings.Contains(run.stdout, "Approved 1 of 2 request(s).") {
		t.Errorf("stdout:\n%s", run.stdout)
	}
}

// A read that fails or is not the asked request sends no decision; the
// run stops there, prints every result and ends with an error.
func TestSeveralIDsApproveStopsAtARequestItCouldNotRead(t *testing.T) {
	answers := map[string]mockHandler{
		"HTTP 502": func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusBadGateway) },
		"empty object": func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{}`))
		},
		"another request": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, http.StatusOK, plainView(t, thirdID))
		},
		"unknown status": func(w http.ResponseWriter, _ *http.Request) {
			v := plainView(t, stubID)
			v.Status = "odd"
			writeJSON(t, w, http.StatusOK, v)
		},
		"not JSON": func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "text/plain")
			_, _ = w.Write([]byte("ok"))
		},
	}
	for name, h := range answers {
		for _, script := range []bool{false, true} {
			t.Run(name, func(t *testing.T) {
				first := plainView(t, stubID)
				if script {
					first = opScriptView(t, stubID)
				}
				views := []api.ApprovalRequestView{first, plainView(t, secondID)}
				override := map[string]mockHandler{"GET /api/v1/approvals/" + stubID: h}
				run := runManyFrom(t, views, override, []string{stubID, secondID}, strings.NewReader("yes\nyes\n"), false, true)
				if run.err == nil {
					t.Error("want an error")
				}
				if len(run.decided) != 0 {
					t.Fatalf("decided = %v; want no decision", run.decided)
				}
				results := manyJSON(t, run.stdout)
				if len(results) != 1 || results[0].ID != stubID || results[0].Outcome != manySkipped ||
					results[0].Detail != manyNotRead(1) {
					t.Errorf("results = %+v; want only request 1, skipped with the stop sentence", results)
				}
				if strings.Contains(run.stderr, "Type yes") {
					t.Errorf("asked after the failed read:\n%s", run.stderr)
				}
			})
		}
	}
}

// The answer typed for a request whose read failed reaches no other
// request: the run stops before it asks again.
func TestSeveralIDsApprovePipedAnswerOfAFailedReadReachesNoOtherRequest(t *testing.T) {
	override := map[string]mockHandler{"GET /api/v1/approvals/" + stubID: func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusBadGateway)
	}}
	views := []api.ApprovalRequestView{plainView(t, stubID), plainView(t, secondID)}
	run := runManyWithRoutes(t, views, override, []string{stubID, secondID}, "yes\nno\n", false)
	if run.err == nil || len(run.decided) != 0 {
		t.Fatalf("err = %v, decided = %v; want a stop and no decision", run.err, run.decided)
	}
	if !strings.Contains(run.stdout, manyNotRead(1)) || !strings.Contains(run.stdout, "Approved 0 of 1 request(s).") {
		t.Errorf("stdout:\n%s", run.stdout)
	}
}

// A connection failure on the read exits as unreachable, after it printed
// the results.
func TestSeveralIDsApproveConnectionFailureExitsAsUnreachable(t *testing.T) {
	for _, jsonOut := range []bool{true, false} {
		override := map[string]mockHandler{
			"GET /api/v1/approvals/" + stubID:   closeConnection(t),
			"GET /api/v1/approvals/" + secondID: closeConnection(t),
		}
		views := []api.ApprovalRequestView{plainView(t, stubID), plainView(t, secondID)}
		run := runManyFrom(t, views, override, []string{stubID, secondID}, strings.NewReader("yes\nyes\n"), false, jsonOut)
		assertExitCode(t, run.err, 3)
		if !strings.Contains(run.stderr, "unreachable") {
			t.Errorf("stderr:\n%s", run.stderr)
		}
		if jsonOut {
			if results := manyJSON(t, run.stdout); len(results) != 1 || results[0].Outcome != manySkipped {
				t.Errorf("results = %+v; want request 1 skipped", results)
			}
		} else if !strings.Contains(run.stdout, manyNotRead(1)) {
			t.Errorf("stdout:\n%s", run.stdout)
		}
	}
}

// A failed read after an earlier approval still prints that approval.
func TestSeveralIDsApproveReportsWhatWasApprovedBeforeAFailedRead(t *testing.T) {
	for _, jsonOut := range []bool{true, false} {
		override := map[string]mockHandler{"GET /api/v1/approvals/" + secondID: func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusBadGateway)
		}}
		views := []api.ApprovalRequestView{plainView(t, stubID), plainView(t, secondID)}
		run := runManyFrom(t, views, override, []string{stubID, secondID}, strings.NewReader("yes\nyes\n"), false, jsonOut)
		if run.err == nil || len(run.decided) != 1 || run.decided[0] != stubID {
			t.Fatalf("err = %v, decided = %v; want an error after request 1 was approved", run.err, run.decided)
		}
		if jsonOut {
			results := manyJSON(t, run.stdout)
			if len(results) != 2 || results[0].ID != stubID || results[0].Outcome != manyApproved {
				t.Errorf("results = %+v; want request 1 approved", results)
			}
		} else if !strings.Contains(run.stdout, "Approved 1 of 2 request(s).") {
			t.Errorf("stdout:\n%s", run.stdout)
		}
	}
}

func TestScriptAnswerMatchesOnlyARealSHA256(t *testing.T) {
	for _, field := range []string{"yes-please", "abc123", testScriptSHA + "0"} {
		preview := map[string]interface{}{"script": "echo hi\n", "script_sha256": field}
		why := askScript(bufio.NewReader(strings.NewReader(field+"\n")), false, io.Discard, preview, "? ")
		if why == "" {
			t.Errorf("hash field %q was approved by typing it", field)
		}
	}
	preview := map[string]interface{}{"script": "echo hi\n", "script_sha256": testScriptSHA}
	if why := askScript(bufio.NewReader(strings.NewReader(testScriptSHA+"\n")), false, io.Discard, preview, "? "); why != "" {
		t.Errorf("a real SHA-256 was refused: %s", why)
	}
}

func TestInOrderStopsAtAScriptStepWithoutAsking(t *testing.T) {
	cases := map[string]groupRow{
		"list row names the operation": {status: "pending", level: "dangerous", dispatch: "ok", scriptOp: true},
		"list row has the preview":     {status: "pending", level: "dangerous", dispatch: "ok", script: true},
		"only the read names it":       {status: "pending", level: "dangerous", dispatch: "ok", detailScriptOp: true},
	}
	for name, row := range cases {
		for _, terminal := range []bool{true, false} {
			t.Run(name, func(t *testing.T) {
				setTerminal(t, terminal)
				rows := []groupRow{{status: "pending", level: "caution", dispatch: "ok"}, row, {status: "pending", level: "caution", dispatch: "ok"}}
				rec, stdout, stderr, err := runInOrderWithMock(t, rows, "yes\n"+testScriptSHA+"\nyes\n", false)
				assertExitCode(t, err, 4)
				if len(rec.decided) != 1 || rec.decided[0] != inOrderID(1) {
					t.Fatalf("decided = %v; want only step 1", rec.decided)
				}
				if !strings.Contains(stdout, onItsOwn(inOrderID(2))) {
					t.Errorf("stdout misses the sentence:\n%s", stdout)
				}
				if strings.Contains(stderr, "step 2 and go on") || strings.Contains(stderr, "Step 2 of 3") {
					t.Errorf("asked about the script step:\n%s", stderr)
				}
			})
		}
	}
}

func TestInOrderSendsNoDecisionForAStepItCouldNotRead(t *testing.T) {
	other, _ := json.Marshal(groupViews(t, []groupRow{{status: "pending", level: "caution"}, {status: "pending", level: "caution"}})[1])
	cases := map[string]groupRow{
		"HTTP 502":        {status: "pending", level: "caution", dispatch: "ok", detailHT: http.StatusBadGateway},
		"not JSON":        {status: "pending", level: "caution", dispatch: "ok", detailNoBody: true},
		"empty object":    {status: "pending", level: "caution", dispatch: "ok", detailBody: `{}`},
		"another request": {status: "pending", level: "caution", dispatch: "ok", detailBody: string(other)},
		"script, HTTP 502": {status: "pending", level: "dangerous", dispatch: "ok", scriptOp: true,
			detailHT: http.StatusBadGateway},
	}
	for name, row := range cases {
		t.Run(name, func(t *testing.T) {
			setTerminal(t, false)
			rows := []groupRow{row, {status: "pending", level: "caution", dispatch: "ok"}}
			rec, _, stderr, err := runInOrderWithMock(t, rows, yesAll, false)
			if err == nil || len(rec.decided) != 0 {
				t.Fatalf("err = %v, decided = %v; want a stop and no decision", err, rec.decided)
			}
			if strings.Contains(stderr, "Type yes") {
				t.Errorf("asked although the step could not be read:\n%s", stderr)
			}
		})
	}
}

// A failed read after an earlier approval still prints that approval.
func TestInOrderReportsWhatWasApprovedBeforeAFailedRead(t *testing.T) {
	setTerminal(t, false)
	rows := []groupRow{
		{status: "pending", level: "caution", dispatch: "ok"},
		{status: "pending", level: "caution", dispatch: "ok", detailHT: http.StatusBadGateway},
	}
	rec, stdout, _, err := runInOrderWithMock(t, rows, yesAll, true)
	if err == nil || len(rec.decided) != 1 {
		t.Fatalf("err = %v, decided = %v; want a stop after step 1", err, rec.decided)
	}
	var res inOrderResult
	if jerr := json.Unmarshal([]byte(stdout), &res); jerr != nil {
		t.Fatalf("stdout is not JSON: %v\n%s", jerr, stdout)
	}
	if len(res.Steps) != 2 || res.Steps[0].Outcome != stepApproved || res.Steps[1].Outcome != stepStopped {
		t.Errorf("steps = %+v; want step 1 approved and step 2 stopped", res.Steps)
	}
}

// Answers on a pipe reach only the step they were asked for.
func TestInOrderPipedAnswersReachOnlyTheAskedStep(t *testing.T) {
	setTerminal(t, false)
	rows := []groupRow{
		{status: "approved", level: "caution", result: api.ApprovalResultStateExecuted},
		{status: "pending", level: "caution", dispatch: "ok"},
		{status: "pending", level: "caution", dispatch: "ok"},
	}
	rec, _, _, err := runInOrderWithMock(t, rows, "yes\n\n", false)
	assertExitCode(t, err, 4)
	if len(rec.decided) != 1 || rec.decided[0] != inOrderID(2) {
		t.Fatalf("decided = %v; want only step 2", rec.decided)
	}
}

// With two pending steps on a pipe, each answer reaches only its own step.
func TestInOrderTwoStepsOnAPipe(t *testing.T) {
	setTerminal(t, false)
	rows := []groupRow{
		{status: "pending", level: "caution", dispatch: "ok"},
		{status: "pending", level: "caution", dispatch: "ok"},
	}
	rec, _, _, err := runInOrderWithMock(t, rows, "yes\nno\n", false)
	assertExitCode(t, err, 4)
	if len(rec.decided) != 1 || rec.decided[0] != inOrderID(1) {
		t.Fatalf("decided = %v; want only step 1", rec.decided)
	}
}
