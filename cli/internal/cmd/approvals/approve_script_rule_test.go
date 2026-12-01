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

// The tests in this file check that every approve path decides the same
// way whether a request runs a script, and that several ids and
// --in-order approve a script only after it was shown and confirmed.

// noScriptViews returns script requests whose script MEHO did not send:
// no preview at all, a preview without the script, and a preview that
// says MEHO could not build it.
func noScriptViews(t *testing.T) map[string]api.ApprovalRequestView {
	noPreview := newApprovalView(t, "pending", "")
	noPreview.OpId = scriptOpID
	noPreview.ProposedEffect = map[string]interface{}{"safety_level": "dangerous"}
	return map[string]api.ApprovalRequestView{
		"no preview":       noPreview,
		"preview, no text": scriptRunView(t, map[string]interface{}{"preview_unavailable": true}),
		"not built":        scriptRunView(t, map[string]interface{}{"script_unavailable": "the stored script could not be read"}),
	}
}

func plainSecond(t *testing.T) api.ApprovalRequestView {
	v := newApprovalView(t, "pending", "")
	v.Id = uuid.MustParse(secondID)
	return v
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
	byPreview := shaScriptView(t)
	byPreview.OpId = "other.op"
	if preview, isScript := scriptRequest(&byPreview); !isScript || preview == nil {
		t.Errorf("a script preview on another operation: isScript = %v, preview = %v", isScript, preview)
	}
}

func TestSeveralIDsApproveOfAScriptShowsItAndTakesYesFromATerminal(t *testing.T) {
	run := runMany(t, []api.ApprovalRequestView{shaScriptView(t), plainSecond(t)}, []string{stubID, secondID}, "yes\nyes\n", true)
	if run.err != nil || len(run.decided) != 2 {
		t.Fatalf("err = %v, decided = %v; want both approved\nstderr:\n%s", run.err, run.decided, run.stderr)
	}
	for _, want := range []string{"Script to run", "| echo hi", "SHA-256:          " + testScriptSHA} {
		if !strings.Contains(run.stderr, want) {
			t.Errorf("stderr misses %q:\n%s", want, run.stderr)
		}
	}
}

func TestSeveralIDsApproveSkipsAScriptMEHODidNotSend(t *testing.T) {
	for name, view := range noScriptViews(t) {
		t.Run(name, func(t *testing.T) {
			run := runMany(t, []api.ApprovalRequestView{view, plainSecond(t)}, []string{stubID, secondID}, "yes\nyes\n", true)
			if run.err != nil || len(run.decided) != 1 || run.decided[0] != secondID {
				t.Fatalf("err = %v, decided = %v; want only the request without a script", run.err, run.decided)
			}
			if !strings.Contains(run.stdout, "skipped: "+scriptNotShown) {
				t.Errorf("stdout does not say why:\n%s", run.stdout)
			}
			if strings.Contains(run.stderr, "to approve request 1 of 2") {
				t.Errorf("asked about a script that was not shown:\n%s", run.stderr)
			}
		})
	}
}

// A skipped script request reads its own answer line, so the answer
// meant for it never reaches the next request.
func TestSeveralIDsApproveSkippedScriptUsesUpItsOwnAnswer(t *testing.T) {
	first := noScriptViews(t)["no preview"]
	second := shaScriptView(t)
	second.Id = uuid.MustParse(secondID)
	run := runMany(t, []api.ApprovalRequestView{first, second}, []string{stubID, secondID}, testScriptSHA+"\n\n", false)
	if len(run.decided) != 0 {
		t.Fatalf("decided = %v; want nothing approved\nstdout:\n%s", run.decided, run.stdout)
	}
	if !strings.Contains(run.stdout, "you did not type yes or the script's SHA-256") {
		t.Errorf("stdout:\n%s", run.stdout)
	}
}

func TestSeveralIDsApproveOfAScriptRefusesAnEmptyAnswer(t *testing.T) {
	run := runMany(t, []api.ApprovalRequestView{shaScriptView(t), plainSecond(t)}, []string{stubID, secondID}, "", true)
	if len(run.decided) != 0 {
		t.Fatalf("decided = %v; want nothing approved", run.decided)
	}
	if !strings.Contains(run.stdout, "you did not type yes or the script's SHA-256") {
		t.Errorf("stdout:\n%s", run.stdout)
	}
}

func TestSeveralIDsApproveOfAScriptRefusesYesFromAPipe(t *testing.T) {
	run := runMany(t, []api.ApprovalRequestView{shaScriptView(t), plainSecond(t)}, []string{stubID, secondID}, "yes\nyes\n", false)
	if len(run.decided) != 1 || run.decided[0] != secondID {
		t.Fatalf("decided = %v; want only the request without a script", run.decided)
	}
	if !strings.Contains(run.stdout, "yes is only taken from a terminal") {
		t.Errorf("stdout:\n%s", run.stdout)
	}
}

func TestSeveralIDsApproveDoesNotApproveAScriptWhoseReadFails(t *testing.T) {
	cases := map[string]mockHandler{
		"read fails": func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusBadGateway)
		},
		"no request in the answer": func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "text/plain")
			_, _ = w.Write([]byte("ok"))
		},
	}
	for name, h := range cases {
		t.Run(name, func(t *testing.T) {
			override := map[string]mockHandler{"GET /api/v1/approvals/" + stubID: h}
			run := runManyWithRoutes(t, []api.ApprovalRequestView{shaScriptView(t), plainSecond(t)}, override,
				[]string{stubID, secondID}, testScriptSHA+"\nyes\n", false)
			if run.err == nil || len(run.decided) != 0 {
				t.Fatalf("err = %v, decided = %v; want an error and nothing approved", run.err, run.decided)
			}
			if strings.Contains(run.stderr, "Type yes") {
				t.Errorf("asked although the request could not be read:\n%s", run.stderr)
			}
		})
	}
}

func setTerminal(t *testing.T, terminal bool) {
	t.Helper()
	old := inputIsTerminal
	inputIsTerminal = func(io.Reader) bool { return terminal }
	t.Cleanup(func() { inputIsTerminal = old })
}

func TestInOrderScriptStepShowsTheScriptAndTakesYesFromATerminal(t *testing.T) {
	setTerminal(t, true)
	rows := []groupRow{{status: "pending", level: "dangerous", dispatch: "ok", script: true, scriptOp: true}}
	rec, _, stderr, err := runInOrderWithMock(t, rows, "yes\n", false)
	if err != nil || len(rec.decided) != 1 {
		t.Fatalf("err = %v, decided = %v; want the step approved", err, rec.decided)
	}
	for _, want := range []string{"Script to run", "| echo hi", "SHA-256:          " + testScriptSHA} {
		if !strings.Contains(stderr, want) {
			t.Errorf("stderr misses %q:\n%s", want, stderr)
		}
	}
}

func TestInOrderStopsAtAScriptStepWithNoPreview(t *testing.T) {
	setTerminal(t, true)
	rows := []groupRow{
		{status: "pending", level: "dangerous", dispatch: "ok", scriptOp: true},
		{status: "pending", level: "caution", dispatch: "ok"},
	}
	rec, stdout, stderr, err := runInOrderWithMock(t, rows, yesAll, false)
	assertExitCode(t, err, 4)
	if len(rec.decided) != 0 {
		t.Fatalf("decided = %v; want nothing approved", rec.decided)
	}
	if !strings.Contains(stdout, scriptNotShown) {
		t.Errorf("stdout does not say why it stopped:\n%s", stdout)
	}
	if strings.Contains(stderr, "to approve step 1") {
		t.Errorf("asked about a script that was not shown:\n%s", stderr)
	}
}

func TestInOrderStopsAtAScriptStepWhoseReadGivesNoRequest(t *testing.T) {
	setTerminal(t, true)
	rows := []groupRow{
		{status: "pending", level: "dangerous", dispatch: "ok", script: true, scriptOp: true, detailNoBody: true},
		{status: "pending", level: "caution", dispatch: "ok"},
	}
	rec, stdout, _, err := runInOrderWithMock(t, rows, yesAll, false)
	assertExitCode(t, err, 4)
	if len(rec.decided) != 0 {
		t.Fatalf("decided = %v; want nothing approved", rec.decided)
	}
	if !strings.Contains(stdout, scriptNotShown) {
		t.Errorf("stdout does not say why it stopped:\n%s", stdout)
	}
}

func TestInOrderStopsAtAScriptStepWhoseReadFails(t *testing.T) {
	setTerminal(t, true)
	rows := []groupRow{
		{status: "pending", level: "dangerous", dispatch: "ok", script: true, scriptOp: true, detailHT: http.StatusBadGateway},
		{status: "pending", level: "caution", dispatch: "ok"},
	}
	rec, _, _, err := runInOrderWithMock(t, rows, yesAll, false)
	if err == nil || len(rec.decided) != 0 {
		t.Fatalf("err = %v, decided = %v; want an error and nothing approved", err, rec.decided)
	}
}

func TestInOrderScriptStepRefusesYesFromAPipeAndAnEmptyAnswer(t *testing.T) {
	for name, tc := range map[string]struct {
		stdin    string
		terminal bool
		why      string
	}{
		"yes from a pipe":  {"yes\n", false, "yes is only taken from a terminal"},
		"an empty answer":  {"", true, "you did not type yes or the script's SHA-256"},
		"another word too": {"ok\n", true, "you did not type yes or the script's SHA-256"},
	} {
		t.Run(name, func(t *testing.T) {
			setTerminal(t, tc.terminal)
			rows := []groupRow{{status: "pending", level: "dangerous", dispatch: "ok", script: true, scriptOp: true}}
			rec, stdout, _, err := runInOrderWithMock(t, rows, tc.stdin, false)
			assertExitCode(t, err, 4)
			if len(rec.decided) != 0 {
				t.Fatalf("decided = %v; want nothing approved", rec.decided)
			}
			if !strings.Contains(stdout, tc.why) {
				t.Errorf("stdout misses %q:\n%s", tc.why, stdout)
			}
		})
	}
}

func TestInOrderStepWithoutAScriptWhoseReadGivesNoRequestStillAsks(t *testing.T) {
	setTerminal(t, false)
	rows := []groupRow{{status: "pending", level: "caution", dispatch: "ok", detailNoBody: true}}
	rec, _, stderr, err := runInOrderWithMock(t, rows, "yes\n", false)
	if err != nil || len(rec.decided) != 1 {
		t.Fatalf("err = %v, decided = %v; want the step approved as before", err, rec.decided)
	}
	if !strings.Contains(stderr, "Type yes to approve step 1 and go on") {
		t.Errorf("stderr:\n%s", stderr)
	}
}

// A read that is not the asked request stops a listed script step, and
// a read of the step without its script stops it too. Nothing is sent.
func TestInOrderStopsAtAListedScriptStepWhoseReadIsNotThatRequest(t *testing.T) {
	other := `{"id":"` + secondID + `","status":"pending","op_id":"other.op"}`
	for name, tc := range map[string]struct{ body, why string }{
		"empty object":   {`{}`, stepNotRead},
		"another id":     {other, stepNotRead},
		"unknown status": {`{"id":"` + inOrderID(1) + `","status":"odd","op_id":"other.op"}`, stepNotRead},
		"no script read": {`{"id":"` + inOrderID(1) + `","status":"pending","op_id":"other.op"}`, scriptNotShown},
	} {
		body := tc.body
		t.Run(name, func(t *testing.T) {
			setTerminal(t, false)
			rows := []groupRow{
				{status: "pending", level: "dangerous", dispatch: "ok", script: true, scriptOp: true, detailBody: body},
				{status: "pending", level: "caution", dispatch: "ok"},
			}
			rec, stdout, stderr, err := runInOrderWithMock(t, rows, "yes\nyes\n", false)
			assertExitCode(t, err, 4)
			if len(rec.decided) != 0 {
				t.Fatalf("decided = %v; want nothing approved", rec.decided)
			}
			if !strings.Contains(stdout, tc.why) {
				t.Errorf("stdout does not say why it stopped:\n%s", stdout)
			}
			if strings.Contains(stderr, "to approve step 1") {
				t.Errorf("asked about a script that was not shown:\n%s", stderr)
			}
		})
	}
}

// A read that gives another request, or a request with an unknown status,
// stops the step also when its list row runs no script. The read may hold
// a script.
func TestInOrderStopsAtAStepWhoseReadIsNotThatRequest(t *testing.T) {
	preview := `"proposed_effect":{"preview":{"script":"echo hi\n","script_sha256":"` + testScriptSHA + `"}}`
	for name, body := range map[string]string{
		"unknown status": `{"id":"` + inOrderID(1) + `","status":"odd","op_id":"other.op",` + preview + `}`,
		"another id":     `{"id":"` + secondID + `","status":"pending","op_id":"other.op",` + preview + `}`,
	} {
		t.Run(name, func(t *testing.T) {
			setTerminal(t, false)
			rows := []groupRow{
				{status: "pending", level: "caution", dispatch: "ok", detailBody: body},
				{status: "pending", level: "caution", dispatch: "ok"},
			}
			rec, stdout, stderr, err := runInOrderWithMock(t, rows, "yes\nyes\n", false)
			assertExitCode(t, err, 4)
			if len(rec.decided) != 0 {
				t.Fatalf("decided = %v; want no decision sent", rec.decided)
			}
			if !strings.Contains(stdout, stepNotRead) {
				t.Errorf("stdout does not say why it stopped:\n%s", stdout)
			}
			if strings.Contains(stderr, "to approve step 1") {
				t.Errorf("asked about a step that was not read:\n%s", stderr)
			}
		})
	}
}

func TestSeveralIDsApproveStopsWhenTheReadIsNotThatRequest(t *testing.T) {
	for name, body := range map[string]string{
		"empty object":   `{}`,
		"another id":     `{"id":"` + secondID + `","status":"pending","op_id":"other.op"}`,
		"unknown status": `{"id":"` + stubID + `","status":"odd","op_id":"other.op"}`,
	} {
		t.Run(name, func(t *testing.T) {
			override := map[string]mockHandler{"GET /api/v1/approvals/" + stubID: func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(body))
			}}
			run := runManyWithRoutes(t, []api.ApprovalRequestView{shaScriptView(t), plainSecond(t)}, override,
				[]string{stubID, secondID}, "yes\nyes\n", true)
			if run.err == nil || len(run.decided) != 0 {
				t.Fatalf("err = %v, decided = %v; want an error and nothing approved", run.err, run.decided)
			}
			if !strings.Contains(run.stderr, notThatRequest(stubID)) {
				t.Errorf("stderr does not say why:\n%s", run.stderr)
			}
		})
	}
}

func notThatRequest(id string) string {
	return "MEHO did not answer with request " + id + ", so it was not shown and no decision was sent for it."
}

// A read later in the run that is not that request still prints what was
// approved before it.
func TestSeveralIDsApproveReportsWhatWasApprovedBeforeABrokenRead(t *testing.T) {
	first := newApprovalView(t, "pending", "")
	override := map[string]mockHandler{"GET /api/v1/approvals/" + secondID: func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{}`))
	}}
	run := runManyFrom(t, []api.ApprovalRequestView{first, plainSecond(t)}, override,
		[]string{stubID, secondID}, strings.NewReader("yes\nyes\n"), false, true)
	if run.err == nil || len(run.decided) != 1 || run.decided[0] != stubID {
		t.Fatalf("err = %v, decided = %v; want an error after request 1 was approved", run.err, run.decided)
	}
	var results []struct{ ID, Outcome string }
	if err := json.Unmarshal([]byte(run.stdout), &results); err != nil {
		t.Fatalf("stdout is not JSON: %v\n%s", err, run.stdout)
	}
	if len(results) != 1 || results[0].ID != stubID || results[0].Outcome != manyApproved {
		t.Errorf("results = %+v; want request 1 approved", results)
	}
	if !strings.Contains(run.stderr, notThatRequest(secondID)) || strings.Contains(run.stderr, "nothing was approved") {
		t.Errorf("stderr:\n%s", run.stderr)
	}
}

// A hash field that is not 64 hex characters cannot be typed as the answer.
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

// failingReader fails the test when anything reads from it.
type failingReader struct{ t *testing.T }

func (r failingReader) Read([]byte) (int, error) {
	r.t.Error("a skipped script request read a line from the terminal")
	return 0, io.EOF
}

func TestSkippedScriptRequestReadsNothingFromATerminal(t *testing.T) {
	d := noScriptViews(t)["no preview"]
	why, isScript := askListedScript(bufio.NewReader(failingReader{t}), true, io.Discard, &d, false, "? ")
	if !isScript || why != scriptNotShown {
		t.Errorf("why = %q, isScript = %v; want the request skipped", why, isScript)
	}
}

// With several ids on a pipe, a request that is not pending takes its own
// answer line, so the next request never gets it. At a terminal the skip
// reads nothing.
func TestSeveralIDsApproveSkippedRequestTakesItsOwnAnswerLine(t *testing.T) {
	first := shaScriptView(t)
	first.Status = api.ApprovalRequestStatusApproved
	second := shaScriptView(t)
	second.Id = uuid.MustParse(secondID)
	run := runMany(t, []api.ApprovalRequestView{first, second}, []string{stubID, secondID}, testScriptSHA+"\n\n", false)
	if len(run.decided) != 0 {
		t.Fatalf("decided = %v; want no decision sent\nstdout:\n%s", run.decided, run.stdout)
	}

	firstOnly := []api.ApprovalRequestView{first}
	run = runManyFrom(t, firstOnly, nil, []string{stubID}, failingReader{t}, true, false)
	if run.err != nil || len(run.decided) != 0 || !strings.Contains(run.stdout, "not pending") {
		t.Errorf("err = %v, decided = %v; want the request skipped\nstdout:\n%s", run.err, run.decided, run.stdout)
	}
}
