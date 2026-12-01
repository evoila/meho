// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"bufio"
	"errors"
	"fmt"
	"io"

	"github.com/google/uuid"
	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/auth"
	"github.com/evoila/meho/cli/internal/backplane"
	"github.com/evoila/meho/cli/internal/output"
)

// Outcomes of one request of a several-ids approve.
const (
	manyApproved = "approved"
	manySkipped  = "skipped"
)

// manyResult is one request of a several-ids approve, for --json.
type manyResult struct {
	ID      string                   `json:"id"`
	Outcome string                   `json:"outcome"`
	Detail  string                   `json:"detail,omitempty"`
	Request *api.ApprovalRequestView `json:"request,omitempty"`
	// decided is the /decide answer; it says whether the approve was a
	// self-approval (#3329). The --json output has the same facts in
	// request (reviewed_by and principal_sub).
	decided *api.DecideResponseBody
}

// runApproveMany approves several requests in one run, with one approval
// sign-in (#5515). It shows each request and asks for a yes for each
// one: each approval is a separate decision about one request. A request
// that is not pending, or that the person does not say yes to, is
// skipped. The run stops at the first request MEHO refuses.
func runApproveMany(cmd *cobra.Command, idArgs []string, reason string, jsonOut bool, backplaneOverride string) error {
	ids := make([]uuid.UUID, 0, len(idArgs))
	seen := make(map[uuid.UUID]bool, len(idArgs))
	for _, a := range idArgs {
		id, err := parseRequestID(a)
		if err != nil {
			return output.RenderError(cmd.ErrOrStderr(), output.Unexpected(err.Error()), jsonOut)
		}
		if seen[id] {
			return output.RenderError(cmd.ErrOrStderr(), output.Usage(fmt.Sprintf(
				"the id %s is given twice. Give each id once. Nothing was approved.", id)), jsonOut)
		}
		seen[id] = true
		ids = append(ids, id)
	}
	backplaneURL, err := backplane.Resolve(backplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), jsonOut)
	}
	client, cerr := newAuthedClient(cmd.Context(), cmd, backplaneURL, jsonOut)
	if cerr != nil {
		return cerr
	}

	ctx := cmd.Context()
	signIn := newApprovalSignIn(client, cmd.ErrOrStderr())
	in := bufio.NewReader(cmd.InOrStdin())
	terminal := inputIsTerminal(cmd.InOrStdin())
	body := api.DecideRequestBody{Decision: "approved"}
	if reason != "" {
		r := reason
		body.Reason = &r
	}
	results := make([]manyResult, 0, len(ids))
	for i, id := range ids {
		res := manyResult{ID: id.String()}
		detail, err := fetchDetail(ctx, client, id)
		if err != nil {
			return routeRequestError(cmd, backplaneURL, err, jsonOut)
		}
		if detail == nil || detail.Id != id || !knownStatus(detail.Status) {
			printManySummary(cmd, results, jsonOut)
			return output.RenderError(cmd.ErrOrStderr(), output.Unexpected(fmt.Sprintf(
				"MEHO did not answer with request %s, so it was not shown and no decision was sent for it.", id)),
				jsonOut)
		}
		switch {
		case detail.Status != api.ApprovalRequestStatusPending:
			if !terminal {
				_, _ = in.ReadString('\n')
			}
			res.Outcome, res.Detail = manySkipped, fmt.Sprintf("it is %s, not pending", detail.Status)
		default:
			showRequest(cmd.ErrOrStderr(), fmt.Sprintf("Request %d of %d:", i+1, len(ids)), detail)
			if why := askMany(in, terminal, cmd.ErrOrStderr(), detail, i+1, len(ids)); why != "" {
				res.Outcome, res.Detail = manySkipped, why
				break
			}
			resp, err := sendDecide(ctx, client, id, body, signIn, isDestructive(detail))
			if err != nil {
				printManySummary(cmd, results, jsonOut)
				var noBrowser *auth.NoBrowserError
				if errors.As(err, &noBrowser) {
					return output.RenderError(cmd.ErrOrStderr(), noBrowserError(noBrowser.URL), jsonOut)
				}
				return routeApproveError(cmd, backplaneURL, err, jsonOut)
			}
			res.Outcome = manyApproved
			res.decided = resp.JSON200
			res.Request, err = fetchDetail(ctx, client, id)
			if err != nil {
				return routeRequestError(cmd, backplaneURL, err, jsonOut)
			}
		}
		results = append(results, res)
		if !jsonOut {
			printManyResult(cmd.OutOrStdout(), res)
		}
	}
	printManySummary(cmd, results, jsonOut)
	return nil
}

// askMany asks about request n of total. It returns "" when the person
// may approve, or why the request is skipped. A request that runs a script
// gets the same check as a one-id approve: yes only from a terminal, or
// the script's matching SHA-256. When MEHO did not send its script, it is
// skipped.
func askMany(in *bufio.Reader, terminal bool, w io.Writer, detail *api.ApprovalRequestView, n, total int) string {
	if why, isScript := askListedScript(in, terminal, w, detail, false, fmt.Sprintf(
		"Type yes, or the script's SHA-256, to approve request %d of %d. Anything else skips it: ", n, total)); isScript {
		return why
	}
	if !askYes(in, w, fmt.Sprintf("Type yes to approve request %d of %d. Anything else skips it: ", n, total)) {
		return "you did not type yes"
	}
	return ""
}

func printManyResult(w io.Writer, res manyResult) {
	if res.Outcome == manyApproved && res.Request != nil {
		printDecision(w, res.ID, res.Request, res.decided)
		return
	}
	fmt.Fprintf(w, "approval_request %s skipped: %s\n", res.ID, res.Detail)
}

// printManySummary prints the results: the JSON list, or one line with
// the counts.
func printManySummary(cmd *cobra.Command, results []manyResult, jsonOut bool) {
	if jsonOut {
		_ = output.PrintJSON(cmd.OutOrStdout(), results)
		return
	}
	approved := 0
	for _, r := range results {
		if r.Outcome == manyApproved {
			approved++
		}
	}
	fmt.Fprintf(cmd.OutOrStdout(), "\nApproved %d of %d request(s).\n", approved, len(results))
}
