// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"bytes"
	"strings"
	"testing"
)

func TestShowNamesAReveal(t *testing.T) {
	d := newApprovalView(t, "pending", "")
	yes := true
	d.RevealSecret = &yes
	cmd, stdout, _ := newCapturingCmd(t)

	printDetail(cmd, &d)

	if !strings.HasPrefix(stdout.String(), revealNotice+"\n") {
		t.Errorf("show output does not start with the reveal line:\n%s", stdout.String())
	}
}

func TestApprovePromptNamesAReveal(t *testing.T) {
	d := newApprovalView(t, "pending", "")
	yes := true
	d.RevealSecret = &yes
	var buf bytes.Buffer

	showRequest(&buf, "Request 1 of 1:", &d)

	if !strings.Contains(buf.String(), "\n  "+revealNotice+"\n") {
		t.Errorf("approve prompt misses the reveal line:\n%s", buf.String())
	}
}

// TestRevealTextsNameOnlyTheButtonOnTheValuePage: the line of every
// approval view and the note after an approve say the same step as the
// approve answer of the backplane, and name no other way to the value.
func TestRevealTextsNameOnlyTheButtonOnTheValuePage(t *testing.T) {
	step := `presses "Show value" on its value page in the web console`
	if showValueStep != step {
		t.Fatalf("the step must use the words of the approve answer; got %q", showValueStep)
	}
	note := requesterFetchNote(stubID, nil)
	texts := map[string]string{"view line": revealNotice, "note": note, "help": inOrderHelp}
	for name, text := range texts {
		if !strings.Contains(text, step) {
			t.Errorf("%s must name the button on the value page; got %q", name, text)
		}
		for _, gone := range []string{"/api/v1/", "POST", "meho secret", "call_operation", "MCP", "gets the"} {
			if strings.Contains(text, gone) {
				t.Errorf("%s must name only the value page, not %q; got %q", name, gone, text)
			}
		}
	}
	if !strings.Contains(note, step+" (`/ui/secret-values/"+stubID+"`)") {
		t.Errorf("the note must name the value page of the request; got %q", note)
	}
}

// TestApproveHelpSaysWhenASecretValueRequestRuns: the help of approve does
// not say that every approval runs the operation at once. For a request
// that shows secret values it names the button and the path of the value
// page, with the words of the approve answer.
func TestApproveHelpSaysWhenASecretValueRequestRuns(t *testing.T) {
	page := showValueStep + " (`/ui/secret-values/<id>`)"
	for name, text := range map[string]string{"--in-order": inOrderHelp, "--wait": approveWaitHelp} {
		if !strings.Contains(text, "the person who asked "+page) {
			t.Errorf("the %s help must name the value page of the request; got %q", name, text)
		}
		for _, gone := range []string{"meho secret", "names the command", "gets the value"} {
			if strings.Contains(text, gone) {
				t.Errorf("the %s help must name only the value page, not %q; got %q", name, gone, text)
			}
		}
	}
	if strings.Contains(inOrderHelp, "it runs the operation at once and has") {
		t.Errorf("the --in-order help must not say that every step runs at once; got %q", inOrderHelp)
	}
	if !strings.Contains(inOrderHelp, "with one exception: approving a request that shows secret values runs nothing") {
		t.Errorf("the --in-order help must name the exception; got %q", inOrderHelp)
	}
}

func TestNoRevealLineWithoutTheFlag(t *testing.T) {
	for name, flag := range map[string]*bool{"absent": nil, "false": new(bool)} {
		d := newApprovalView(t, "pending", "")
		d.RevealSecret = flag
		cmd, stdout, _ := newCapturingCmd(t)
		var prompt bytes.Buffer

		printDetail(cmd, &d)
		showRequest(&prompt, "Request 1 of 1:", &d)

		if strings.Contains(stdout.String(), "Hidden values") || strings.Contains(prompt.String(), "Hidden values") {
			t.Errorf("%s: a reveal line without the flag:\n%s\n%s", name, stdout.String(), prompt.String())
		}
	}
}
