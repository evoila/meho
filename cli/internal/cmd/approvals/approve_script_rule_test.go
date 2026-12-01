// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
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
