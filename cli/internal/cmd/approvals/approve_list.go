// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/google/uuid"
	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/output"
)

// listHelp is the part of `meho approvals approve --help` that explains
// one passkey touch for the steps of a change.
const listHelp = "One touch for a change: when MEHO needs a passkey touch, " +
	"--in-order and several ids of one change ticket first ask MEHO for one " +
	"list. approve prints how many steps the list has, what they do, one " +
	"match code and one link. The page shows every step. You can take steps " +
	"out there; the page then shows a new match code. One touch approves the " +
	"list. MEHO runs the steps one after the other and stops at the first " +
	"that does not end OK; the steps after it still wait. approve prints how " +
	"each step ended and exits non-zero when a step was not approved or did " +
	"not run OK. A list has at most 50 steps. A list with a destructive step " +
	"is approved only in the installed MEHO app on a phone. With --in-order, " +
	"--exclude <id> leaves a waiting request out. When MEHO cannot make a " +
	"list (for example a step runs a script), approve says why and asks " +
	"about the requests one by one."

// listNotFound is MEHO's detail for a list it does not know.
const listNotFound = "approval_list_not_found"

// approvalList is the list MEHO made, with its touch link.
type approvalList struct {
	view *api.ApprovalListLinkView
	link *touchLink
}

// listRefusal is the 409 answer of POST /api/v1/approvals/lists.
type listRefusal struct {
	Detail struct {
		Detail  string `json:"detail"`
		Message string `json:"message"`
		LeftOut []struct {
			ID   string `json:"approval_request_id"`
			OpID string `json:"op_id"`
			Why  string `json:"why"`
		} `json:"left_out"`
	} `json:"detail"`
}

// requestList asks MEHO for one list. nil with no error means there is no
// list, and the caller approves one by one as before: no touch is needed,
// MEHO has no such route, a request is unknown, or MEHO refused the list.
// The reasons of a refusal go to w. Every other answer is an error.
func requestList(
	ctx context.Context, client *api.AuthedClient, w io.Writer, backplaneURL string, body api.ApprovalListBody,
) (*approvalList, error) {
	post := func() (*api.MakeApprovalListLinkApiV1ApprovalsListsPostResponse, error) {
		return client.MakeApprovalListLinkApiV1ApprovalsListsPostWithResponse(ctx, nil, body)
	}
	resp, err := post()
	if err == nil && resp.StatusCode() == http.StatusUnauthorized {
		if err = client.Refresh(ctx); err == nil {
			resp, err = post()
		}
	}
	if err != nil {
		return nil, err
	}
	switch resp.StatusCode() {
	case http.StatusOK:
		if resp.JSON200 == nil || len(resp.JSON200.Lines) == 0 {
			return nil, errBadTouchLink
		}
		link, err := newTouchLink(backplaneURL, &api.TouchLinkView{
			TouchUrl:         resp.JSON200.TouchUrl,
			MatchCode:        resp.JSON200.MatchCode,
			ExpiresInSeconds: resp.JSON200.ExpiresInSeconds,
		})
		if err != nil {
			return nil, err
		}
		return &approvalList{view: resp.JSON200, link: link}, nil
	case http.StatusNotFound, http.StatusMethodNotAllowed:
		return nil, nil
	case http.StatusConflict:
		var refused listRefusal
		if json.Unmarshal(resp.Body, &refused) != nil || refused.Detail.Detail == "" {
			break
		}
		if refused.Detail.Detail != "touch_not_required" {
			fmt.Fprintf(w, "No list for one touch: %s\n", output.SafeText(refused.Detail.Message))
			for _, out := range refused.Detail.LeftOut {
				fmt.Fprintf(w, "  %s %s: %s\n",
					output.SafeText(out.ID), output.SafeText(out.OpID), output.SafeText(out.Why))
			}
			fmt.Fprintln(w, "Going on one by one.")
		}
		return nil, nil
	}
	return nil, &httpResponseError{statusCode: resp.StatusCode(), body: resp.Body}
}

// showList prints what the list does, its match code, link and QR code,
// and opens the link in a browser when it can.
func showList(w io.Writer, list *approvalList, reason string) {
	v := list.view
	fmt.Fprintf(w, "Change %s: %d step(s) for one passkey touch.\n", output.SafeText(v.WorkRef), len(v.Lines))
	if v.Destructive > 0 {
		fmt.Fprintf(w, "WARNING: %d of them delete something. Approve this list on your phone, in the "+
			"installed MEHO app. Another browser shows the list but cannot approve it.\n", v.Destructive)
	}
	for _, g := range v.Summary {
		line := fmt.Sprintf("  %d x %s", g.Count, output.SafeText(g.OpId))
		if g.Target != nil {
			line += " on " + output.SafeText(*g.Target)
		}
		line += " (" + output.SafeText(g.RiskLevel) + ")"
		if g.Removes != nil {
			line += ", removes: " + output.SafeText(*g.Removes)
		}
		fmt.Fprintln(w, line)
	}
	printTouchLink(w, list.link)
	if reason != "" {
		fmt.Fprintln(w, "--reason is not sent with the link. Type the reason on the touch page.")
	}
	if err := openTouchBrowser(list.link.URL); err == nil {
		fmt.Fprintln(w, "The link is open in your browser. You can also use it on another device.")
	}
	fmt.Fprintln(w, "Waiting for the passkey touch ... Press Ctrl-C to stop; the link still works until it ends.")
}

// waitForList reads the list until its run has ended or its link was not
// used in time. MEHO says when either happens, so there is no deadline
// here. A failed read is tried again, up to maxWaitFailures in a row.
func waitForList(ctx context.Context, client *api.AuthedClient, w io.Writer, id uuid.UUID) (*api.ApprovalListRunView, error) {
	failures, started := 0, false
	for reads := 1; ; reads++ {
		timer := time.NewTimer(touchPollDelay(reads))
		select {
		case <-ctx.Done():
			timer.Stop()
			return nil, ctx.Err()
		case <-timer.C:
		}
		run, err := readList(ctx, client, id)
		if err != nil {
			if failures++; failures >= maxWaitFailures {
				return nil, err
			}
			continue
		}
		failures = 0
		switch run.State {
		case api.ApprovalListRunViewStateWaiting:
		case api.ApprovalListRunViewStateRunning:
			if !started {
				started = true
				fmt.Fprintln(w, "Approved with your passkey. MEHO runs the steps ... Press Ctrl-C to stop waiting; the steps go on.")
			}
		default:
			return run, nil
		}
	}
}

func readList(ctx context.Context, client *api.AuthedClient, id uuid.UUID) (*api.ApprovalListRunView, error) {
	get := func() (*api.ShowApprovalListApiV1ApprovalsListsListIdGetResponse, error) {
		return client.ShowApprovalListApiV1ApprovalsListsListIdGetWithResponse(ctx, id, nil)
	}
	resp, err := get()
	if err == nil && resp.StatusCode() == http.StatusUnauthorized {
		if err = client.Refresh(ctx); err == nil {
			resp, err = get()
		}
	}
	if err != nil {
		return nil, err
	}
	if resp.StatusCode() != http.StatusOK || resp.JSON200 == nil {
		if strings.Contains(string(resp.Body), listNotFound) {
			return nil, touchError("MEHO does not know this list any more. Check the requests with `meho approvals list`")
		}
		return nil, &httpResponseError{statusCode: resp.StatusCode(), body: resp.Body}
	}
	switch resp.JSON200.State {
	case api.ApprovalListRunViewStateWaiting, api.ApprovalListRunViewStateRunning, api.ApprovalListRunViewStateEnded,
		api.ApprovalListRunViewStateDone, api.ApprovalListRunViewStateStopped:
		return resp.JSON200, nil
	}
	return nil, touchError("MEHO sent a list state the CLI does not know. Check the requests with `meho approvals list`")
}

// listOutcome is how one request of the list ended: outcome is one of
// stepApproved, stepStopped and stepNotRun.
type listOutcome struct {
	outcome, detail, status string
}

// listOutcomes is the outcome of each request in run, by request id. A
// request that is not there was not part of the list. A step ran OK only
// when MEHO says that it is approved and its result is "executed"; the
// state of the list alone is not enough.
func listOutcomes(run *api.ApprovalListRunView) map[uuid.UUID]listOutcome {
	out := make(map[uuid.UUID]listOutcome, len(run.Lines))
	for _, line := range run.Lines {
		res := listOutcome{outcome: stepNotRun, detail: "not approved; it still waits", status: line.Status}
		approved := line.Status == string(api.ApprovalRequestStatusApproved)
		result := (*api.ApprovalResultState)(line.ResultState)
		switch {
		case run.State == api.ApprovalListRunViewStateEnded:
			res.detail = "the touch link ended; not approved with this link"
		case run.StoppedAt != nil && line.Position == *run.StoppedAt:
			res.outcome, res.detail = stepStopped, "the list stopped here"
			if run.Detail != nil {
				res.detail = output.SafeText(*run.Detail)
			}
		case approved && result != nil && *result == api.ApprovalResultStateExecuted:
			res.outcome, res.detail = stepApproved, "approved with your passkey touch; ran OK"
		case approved:
			res.outcome = stepStopped
			res.detail = fmt.Sprintf("approved, but MEHO does not say that it ran OK (run: %s). "+
				"Check the target and `meho approvals show %s`", output.SafeText(runStateLabel(result)), line.ApprovalRequestId)
		case line.Status != string(api.ApprovalRequestStatusPending):
			res.detail = "not approved by this list; it is " + output.SafeText(line.Status)
		}
		out[line.ApprovalRequestId] = res
	}
	return out
}

// listProblem says why not every request was approved and ran OK; "" when
// each was. outcomes is listOutcomes of run; left is the number of requests
// that still wait.
func listProblem(run *api.ApprovalListRunView, outcomes map[uuid.UUID]listOutcome, left int) string {
	switch run.State {
	case api.ApprovalListRunViewStateEnded:
		return "The touch link ended. MEHO approved nothing with it. If you approved the change in the MEHO " +
			"app, check it with `meho approvals list`. Else run the command again for a new link."
	case api.ApprovalListRunViewStateStopped:
		return "The list stopped before its end. The lines above say where and why."
	}
	for _, got := range outcomes {
		if got.outcome != stepApproved {
			return "The list ended, but MEHO does not say that every step ran OK. The lines above say which."
		}
	}
	if left > 0 {
		return fmt.Sprintf("%d request(s) were not in the list and still wait. Run the command again for them.", left)
	}
	return ""
}

// approveAsList asks for one list and hands it over to its touch link.
// The bool is false when there is no list: the caller goes on one by one.
func approveAsList(
	cmd *cobra.Command, client *api.AuthedClient, backplaneURL string, body api.ApprovalListBody, reason string,
) (*api.ApprovalListRunView, bool, error) {
	w := cmd.ErrOrStderr()
	list, err := requestList(cmd.Context(), client, w, backplaneURL, body)
	if err != nil || list == nil {
		return nil, err != nil, err
	}
	showList(w, list, reason)
	run, err := waitForList(cmd.Context(), client, w, list.view.ListId)
	return run, true, err
}

// approveManyAsList approves several ids with one touch. The bool is false
// when MEHO made no list.
func approveManyAsList(
	cmd *cobra.Command, client *api.AuthedClient, backplaneURL string, ids []uuid.UUID, reason string, jsonOut bool,
) (bool, error) {
	run, handled, err := approveAsList(cmd, client, backplaneURL, api.ApprovalListBody{Ids: &ids}, reason)
	if err != nil {
		return true, routeTouchError(cmd, backplaneURL, err, jsonOut)
	}
	if !handled {
		return false, nil
	}
	outcomes := listOutcomes(run)
	results := make([]manyResult, 0, len(ids))
	left := 0
	for _, id := range ids {
		res := manyResult{ID: id.String(), Outcome: manyNotApproved}
		got, inList := outcomes[id]
		switch {
		case !inList:
			left++
			res.Detail = "not in the list; it still waits"
		case got.outcome == stepApproved:
			res.Outcome, res.Detail = manyApproved, got.detail
		case got.status == string(api.ApprovalRequestStatusApproved):
			// The step the list stopped at: approved, but not OK.
			res.Outcome, res.Detail = manyApproved, got.detail
		default:
			res.Detail = got.detail
		}
		results = append(results, res)
		if !jsonOut {
			printManyResult(cmd.OutOrStdout(), res)
			if got.outcome == stepStopped && res.Outcome == manyApproved {
				fmt.Fprintf(cmd.OutOrStdout(), "  %s\n", output.SafeText(res.Detail))
			}
		}
	}
	printManySummary(cmd, results, jsonOut)
	if why := listProblem(run, outcomes, left); why != "" {
		return true, output.RenderError(cmd.ErrOrStderr(), output.Unexpected(why), jsonOut)
	}
	return true, nil
}

// listFits reports whether the pending requests of items can be one list:
// two or more, one of them may need a touch, and every request before the
// last pending one either ran OK or is pending too.
func listFits(items []api.ApprovalRequestView) bool {
	pending, touch := 0, false
	for i := range items {
		switch {
		case items[i].Status == api.ApprovalRequestStatusPending:
			pending++
			touch = touch || mayNeedTouch(levelOf(&items[i]))
		case items[i].Status == api.ApprovalRequestStatusApproved && items[i].ResultState != nil &&
			*items[i].ResultState == api.ApprovalResultStateExecuted:
		default:
			return false
		}
	}
	return pending > 1 && touch
}

// approveChangeAsList approves the pending requests of a change ticket with
// one touch. The bool is false when MEHO made no list.
func approveChangeAsList(
	cmd *cobra.Command,
	client *api.AuthedClient,
	backplaneURL string,
	opts inOrderOpts,
	items []api.ApprovalRequestView,
	exclude []uuid.UUID,
	res inOrderResult,
) (bool, error) {
	if !listFits(items) {
		return false, nil
	}
	body := api.ApprovalListBody{WorkRef: &opts.WorkRef}
	if len(exclude) > 0 {
		body.Exclude = &exclude
	}
	run, handled, err := approveAsList(cmd, client, backplaneURL, body, opts.Reason)
	if err != nil {
		return true, routeTouchError(cmd, backplaneURL, err, opts.JSONOut)
	}
	if !handled {
		return false, nil
	}
	outcomes := listOutcomes(run)
	left := 0
	for i := range items {
		step := newInOrderStep(i+1, &items[i])
		got, inList := outcomes[items[i].Id]
		switch {
		case inList:
			step.Outcome, step.Detail, step.Status = got.outcome, got.detail, got.status
			if got.outcome == stepStopped && res.StoppedAt == 0 {
				res.StoppedAt = step.Step
			}
		case items[i].Status == api.ApprovalRequestStatusPending:
			left++
			step.Outcome, step.Detail = stepNotRun, "not in the list; it still waits"
		default:
			step.Outcome, step.Detail = stepSkipped, "approved earlier and ran OK"
		}
		res.Steps = append(res.Steps, step)
		if !opts.JSONOut {
			printInOrderStep(cmd.OutOrStdout(), step, len(items))
		}
	}
	why := listProblem(run, outcomes, left)
	res.Completed = why == ""
	if opts.JSONOut {
		if err := output.PrintJSON(cmd.OutOrStdout(), res); err != nil {
			return true, err
		}
	} else if res.Completed {
		printInOrderSummary(cmd.OutOrStdout(), res)
	}
	if why != "" {
		return true, output.RenderError(cmd.ErrOrStderr(), output.Unexpected(why), opts.JSONOut)
	}
	return true, nil
}

// withoutExcluded is items without the requests of exclude. Each of them
// must be a waiting request of the change ticket.
func withoutExcluded(items []api.ApprovalRequestView, exclude []uuid.UUID) ([]api.ApprovalRequestView, error) {
	leave := make(map[uuid.UUID]bool, len(exclude))
	for _, id := range exclude {
		leave[id] = true
	}
	kept := make([]api.ApprovalRequestView, 0, len(items))
	for i := range items {
		if leave[items[i].Id] && items[i].Status == api.ApprovalRequestStatusPending {
			delete(leave, items[i].Id)
			continue
		}
		kept = append(kept, items[i])
	}
	for _, id := range exclude {
		if leave[id] {
			return nil, fmt.Errorf("--exclude %s is not a waiting request of this change ticket. Nothing was approved", id)
		}
	}
	if len(exclude) > 0 && !anyPending(kept) {
		return nil, errors.New("--exclude leaves no waiting request of this change ticket. Nothing was approved")
	}
	return kept, nil
}

func anyPending(items []api.ApprovalRequestView) bool {
	for i := range items {
		if items[i].Status == api.ApprovalRequestStatusPending {
			return true
		}
	}
	return false
}
