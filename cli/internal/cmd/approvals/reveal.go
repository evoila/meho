// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"fmt"
	"io"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/output"
)

// revealNotice is the line every approval view prints when the requester
// asked for the hidden values of the answer (reveal_secret: true).
const revealNotice = "Hidden values: approving runs nothing. It runs once, when the requester gets the secret values."

// dispatchWaitingForRequester is the dispatch_status of an approve of a
// request that shows secret values (a read, or an operation that creates a
// credential). Nothing ran: the person who asked gets the value later, once,
// and only for a short time after the approval.
const dispatchWaitingForRequester = "waiting_for_requester"

// waitsForRequester reports whether the /decide answer d says the approved
// request runs only when the person who asked gets the value.
func waitsForRequester(d *api.DecideResponseBody) bool {
	return d != nil && d.DispatchStatus != nil && *d.DispatchStatus == dispatchWaitingForRequester
}

// viewWaitsForRequester reports whether d is an approved request that shows
// secret values and has not run: it runs only when the person who asked
// gets the value.
func viewWaitsForRequester(d *api.ApprovalRequestView) bool {
	return d.Status == api.ApprovalRequestStatusApproved &&
		d.WaitsForRequester != nil && *d.WaitsForRequester &&
		d.ResultState != nil && *d.ResultState == api.ApprovalResultStateNotStarted
}

// cliRevealOp is the one operation whose value `meho secret read` and the
// console button fetch. Every other reveal is fetched on the REST route.
const cliRevealOp = "vault.kv.read"

// revealWays names the ways that give the value of the approved reveal id.
// d is the request. The REST route works for every operation; the command
// line and the console button give only the value of vault.kv.read, so for
// another operation they are named with that limit.
func revealWays(id string, d *api.ApprovalRequestView) string {
	safe := output.SafeText(id)
	if d != nil && d.OpId == cliRevealOp {
		return fmt.Sprintf("`meho secret read --approval %s`, POST /api/v1/approvals/%s/reveal, "+
			"or the \"Show value\" button in the console", safe, safe)
	}
	return fmt.Sprintf("POST /api/v1/approvals/%s/reveal (only for a %s request also "+
		"`meho secret read --approval %s` or the \"Show value\" button in the console)",
		safe, cliRevealOp, safe)
}

// requesterFetchNote says what happens after the approve of such a request.
// d is the request; a request without reveal_secret is a call whose answer
// only the caller gets, and the person who asked sends it once more.
func requesterFetchNote(id string, d *api.ApprovalRequestView) string {
	safe := output.SafeText(id)
	if d != nil && (d.RevealSecret == nil || !*d.RevealSecret) {
		return fmt.Sprintf("Approved. The operation did not run. When a hosted agent run asked and still "+
			"waits, it runs in that wait. Else the person who asked runs it once, within the time limit "+
			"(15 minutes by default): `meho operation call <connector> <operation> --approval %s`, or "+
			"run_approved_request in POST /api/v1/operations/call. Only they get the answer.", safe)
	}
	return fmt.Sprintf("Approved. The operation did not run. It runs once, when the person who asked "+
		"gets the value, within the time limit (15 minutes by default): %s. After the "+
		"time limit, they must ask again.", revealWays(id, d))
}

// approvedStep is the next step after the approve of such a request: the
// step the server sent with the approve answer, else requesterFetchNote.
func approvedStep(serverStep *string, id string, d *api.ApprovalRequestView) string {
	if serverStep != nil && *serverStep != "" {
		return output.SafeText(*serverStep)
	}
	return requesterFetchNote(id, d)
}

// printRevealNotice writes revealNotice, after indent, when the requester of
// d asked for the hidden values of the answer. It writes nothing
// otherwise.
func printRevealNotice(w io.Writer, indent string, d *api.ApprovalRequestView) {
	if d.RevealSecret != nil && *d.RevealSecret {
		fmt.Fprintf(w, "%s%s\n", indent, revealNotice)
	}
}
