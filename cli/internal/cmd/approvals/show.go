// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"context"
	"fmt"
	"io"
	"strings"

	"github.com/google/uuid"
	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/backplane"
	"github.com/evoila/meho/cli/internal/output"
)

// newShowCmd returns the `meho approvals show` command.
//
//	meho approvals show <id> [--script-page N] [--json] [--backplane <url>]
//
// Role: operator. Fetches a single approval request via
// GET /api/v1/approvals/{id} and renders it with proposed_effect and
// the elicitation_url so the operator knows where to POST a decision.
func newShowCmd() *cobra.Command {
	var (
		jsonOut           bool
		backplaneOverride string
		scriptPage        int
	)
	cmd := &cobra.Command{
		Use:   "show <id>",
		Short: "Inspect a pending approval request",
		Long: "show calls GET /api/v1/approvals/{id} and renders the " +
			"full approval request detail: the proposed operation " +
			"(connector, op, target, proposed_effect), its current " +
			"status, the principal that triggered it, and the " +
			"elicitation_url MCP clients can use to post a decision. " +
			"The \"May approve\" line says whether you may approve the " +
			"request, and why not, as MEHO works it out with the same " +
			"checks as the approve (may_approve and may_approve_reason " +
			"in --json). A script of a linux.script.run or " +
			"linux.script.run_as_root request has pages " +
			"of 64 KiB: --script-page N prints page N of the script in " +
			"the \"Script to run\" block (with --json, that page as JSON). " +
			"MEHO keeps the script only while the request waits for " +
			"approval. --json emits the raw JSON envelope.",
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			if cmd.Flags().Changed("script-page") && scriptPage < 1 {
				return output.RenderError(cmd.ErrOrStderr(),
					output.Unexpected("--script-page must be 1 or more"),
					jsonOut,
				)
			}
			return runShow(cmd, args[0], jsonOut, backplaneOverride, scriptPage)
		},
	}
	cmd.Flags().BoolVar(&jsonOut, "json", false,
		"emit raw JSON instead of the human-readable view")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL (defaults to the URL from `meho login`)")
	cmd.Flags().IntVar(&scriptPage, "script-page", 0,
		"print this page (from 1) of the script of a script-run request")
	return cmd
}

func runShow(
	cmd *cobra.Command,
	idArg string,
	jsonOut bool,
	backplaneOverride string,
	scriptPage int,
) error {
	requestID, err := parseRequestID(idArg)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected(err.Error()),
			jsonOut,
		)
	}
	backplaneURL, err := backplane.Resolve(backplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), jsonOut)
	}
	client, cerr := newAuthedClient(cmd.Context(), cmd, backplaneURL, jsonOut)
	if cerr != nil {
		return cerr
	}
	detail, err := fetchDetail(cmd.Context(), client, requestID)
	if err != nil {
		return routeRequestError(cmd, backplaneURL, err, jsonOut)
	}
	if detail == nil {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected("backplane returned 200 OK but no JSON body decoded against ApprovalRequestView"),
			jsonOut,
		)
	}
	if scriptPage > 0 {
		page, err := fetchScriptPage(cmd.Context(), client, requestID, scriptPage)
		if err != nil {
			return renderScriptPageError(cmd, backplaneURL, err, jsonOut)
		}
		if jsonOut {
			return output.PrintJSON(cmd.OutOrStdout(), page)
		}
		detail.ProposedEffect = withScriptPage(detail.ProposedEffect, page)
	}
	if jsonOut {
		return output.PrintJSON(cmd.OutOrStdout(), detail)
	}
	printDetail(cmd, detail)
	return nil
}

// parseRequestID validates the operator's `<id>` arg as a UUID at
// the verb edge. The typed-client's path parameter is
// `openapi_types.UUID` (an alias for `uuid.UUID`); parsing here
// keeps the bad-input error a clean output.Unexpected instead of a
// `fmt.Errorf("invalid UUID: %s")` mid-request or a server-side 422
// after the round-trip. Returns a `uuid.UUID` (assignable to
// `openapi_types.UUID` since the alias resolves to the same type).
func parseRequestID(idArg string) (uuid.UUID, error) {
	id, err := uuid.Parse(idArg)
	if err != nil {
		return uuid.UUID{}, fmt.Errorf("approval-id is not a valid UUID: %s", idArg)
	}
	return id, nil
}

// fetchDetail drives the typed-client `GetApprovalRequestApiV1ApprovalsRequestIdGet`
// endpoint with the same one-shot 401-retry shape `fetchList` uses
// (see comments there for the rationale). Returns `*ApprovalRequestView`
// on success, `*httpResponseError` for a non-2xx response, the
// underlying error for transport-layer failures, and `(nil, nil)`
// if the backplane returned 200 with a body that didn't decode
// against `ApprovalRequestView` (the defensive-nil branch the
// caller surfaces as `output.Unexpected`).
func fetchDetail(
	ctx context.Context,
	client *api.AuthedClient,
	requestID uuid.UUID,
) (*api.ApprovalRequestView, error) {
	resp, err := client.GetApprovalRequestApiV1ApprovalsRequestIdGetWithResponse(ctx, requestID, nil)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode() == 401 {
		if rerr := client.Refresh(ctx); rerr != nil {
			return nil, rerr
		}
		resp, err = client.GetApprovalRequestApiV1ApprovalsRequestIdGetWithResponse(ctx, requestID, nil)
		if err != nil {
			return nil, err
		}
	}
	if resp.StatusCode() < 200 || resp.StatusCode() >= 300 {
		return nil, &httpResponseError{statusCode: resp.StatusCode(), body: resp.Body}
	}
	return resp.JSON200, nil
}

func printDetail(cmd *cobra.Command, d *api.ApprovalRequestView) {
	w := cmd.OutOrStdout()
	rc := d.ReviewerContext
	printRevealNotice(w, "", d)
	// The redacted "what will happen" sentence (#3353) leads the detail so
	// a human reads what the request DOES before scanning the ids below.
	if rc != nil && rc.Summary != nil && *rc.Summary != "" {
		fmt.Fprintf(w, "Summary:      %s\n", output.SafeText(*rc.Summary))
	}
	fmt.Fprintf(w, "ID:           %s\n", d.Id.String())
	fmt.Fprintf(w, "Status:       %s\n", output.SafeText(string(d.Status)))
	if right := approveRightText(d.MayApprove, d.MayApproveReason); right != "" {
		fmt.Fprintf(w, "May approve:  %s\n", output.SafeText(right))
	}
	if d.RightsChange != nil && *d.RightsChange {
		fmt.Fprintln(w, "Rights change: approve this change of rights in the web console")
	}
	fmt.Fprintf(w, "Connector:    %s\n", output.SafeText(d.ConnectorId))
	fmt.Fprintf(w, "Operation:    %s\n", output.SafeText(d.OpId))
	printClassification(w, d.ProposedEffect)
	// Resolved subject of a path-variable op (#3353): the concrete entity
	// (name + moid) recovered from identity params, so the reviewer reads
	// `web-01 (vm-1042)` instead of the unresolved `{vm}` in the op id.
	if rc != nil && rc.Subject != nil && *rc.Subject != "" {
		fmt.Fprintf(w, "Subject:      %s\n", output.SafeText(*rc.Subject))
	}
	if d.TargetId != nil {
		fmt.Fprintf(w, "Target:       %s\n", targetLabel(d.TargetId.String(), rc))
	}
	// Parent composite op for a composite-child park (#3353, #3348 lineage).
	if rc != nil && rc.ParentCompositeOpId != nil && *rc.ParentCompositeOpId != "" {
		fmt.Fprintf(w, "Part of:      %s\n", output.SafeText(*rc.ParentCompositeOpId))
	}
	fmt.Fprintf(w, "Principal:    %s\n", requesterLabel(d.PrincipalSub, d.PrincipalName, d.PrincipalKind))
	if line := peopleBehindLine(d.PeopleBehind, d.PeopleBehindKnown); line != "" {
		fmt.Fprintf(w, "Behind it:    %s\n", output.SafeText(line))
	}
	if d.PrincipalAct != nil {
		fmt.Fprintf(w, "Acting as:    %s\n", output.SafeText(*d.PrincipalAct))
	}
	// Run context (#3353): the change-ticket ref and originating run id, so
	// the reviewer can trace the request to the work that issued it.
	if d.WorkRef != nil && *d.WorkRef != "" {
		fmt.Fprintf(w, "Change ref:   %s\n", output.SafeText(*d.WorkRef))
	}
	if d.RunId != nil {
		fmt.Fprintf(w, "Agent run:    %s\n", d.RunId.String())
	}
	fmt.Fprintf(w, "Params hash:  %s\n", output.SafeText(d.ParamsHash))
	fmt.Fprintf(w, "Created:      %s\n", output.SafeText(d.CreatedAt))
	// The MEHO release the request was made under (#5030). An approval
	// covers one exact release; an update ends waiting requests.
	if d.ReleaseId != nil && *d.ReleaseId != "" {
		fmt.Fprintf(w, "Release:      %s\n", output.SafeText(*d.ReleaseId))
	}
	if d.ExpiresAt != nil {
		fmt.Fprintf(w, "Expires:      %s\n", output.SafeText(*d.ExpiresAt))
	}
	// Why an expired request expired, with the advice to ask again (#5030).
	if d.ExpiredMessage != nil && *d.ExpiredMessage != "" {
		fmt.Fprintf(w, "Expired:      %s\n", output.SafeText(*d.ExpiredMessage))
	}
	if d.ReviewedBy != nil {
		fmt.Fprintf(w, "Reviewed by:  %s\n", principalLabel(*d.ReviewedBy, d.ReviewedByName))
	}
	if d.DecidedAt != nil {
		fmt.Fprintf(w, "Decided at:   %s\n", output.SafeText(*d.DecidedAt))
	}
	// Withdrawn by the sender (#4987): not a decision, so no reviewer.
	if d.WithdrawnAt != nil {
		fmt.Fprintf(w, "Withdrawn:    by the sender at %s\n", output.SafeText(*d.WithdrawnAt))
	}
	if d.WithdrawReason != nil && *d.WithdrawReason != "" {
		fmt.Fprintf(w, "Reason:       %s\n", output.SafeText(*d.WithdrawReason))
	}
	// Delegated decision (#3692): the reviewer acted on another human's
	// written instruction, read off the decision audit row.
	if dl := d.Delegation; dl != nil {
		fmt.Fprintf(w, "Instructed by: %s\n", output.SafeText(dl.InstructedBy))
		fmt.Fprintf(w, "Instruction:  %q\n", dl.Instruction)
		fmt.Fprintf(w, "Refs:         %s\n", output.SafeText(strings.Join(dl.Refs, ", ")))
	}
	printRunOutcome(w, d)
	printOutcomeUnknown(w, d)
	printOutcomeCheck(w, d)
	printResultHint(w, d)
	if d.ProposedEffect != nil {
		printEffect(w, "", "Effect:", d.ProposedEffect)
		printScriptPagesHint(w, d.Id.String(), d.ProposedEffect)
	}
}

// printRunOutcome renders what happened when an approved request ran
// (#3543). "approved" alone does not say whether the change landed: the
// run can fail after the approval. Prints nothing for a request that is
// not approved.
func printRunOutcome(w io.Writer, d *api.ApprovalRequestView) {
	if d.ResultState == nil {
		return
	}
	waits := waitsForStepApproval(d)
	if waits {
		fmt.Fprintln(w, "Run:          a step asked for its own approval")
	} else {
		fmt.Fprintf(w, "Run:          %s\n", output.SafeText(runStateLabel(d.ResultState)))
	}
	o := d.ResumeOutcome
	if o == nil {
		return
	}
	if o.ResumedAt != nil {
		fmt.Fprintf(w, "Run started:  %s\n", output.SafeText(*o.ResumedAt))
	}
	if o.ResultStatus != nil {
		fmt.Fprintf(w, "Run result:   %s\n", output.SafeText(*o.ResultStatus))
	}
	if o.ErrorCode != nil {
		fmt.Fprintf(w, "Error code:   %s\n", output.SafeText(*o.ErrorCode))
	}
	// The run is "ok" when MEHO ran the script, even if the script itself
	// failed. A non-zero exit code must not read as a plain success.
	if o.ExitCode != nil {
		if *o.ExitCode != 0 {
			fmt.Fprintf(w, "Exit code:    %d (the script ran, but it failed)\n", *o.ExitCode)
		} else {
			fmt.Fprintf(w, "Exit code:    %d\n", *o.ExitCode)
		}
	}
	// The next step a failed multi-step operation names (#5377), for
	// example the VM question that holds the change.
	// MEHO does not know if the change happened (#5025). Say what to do. The
	// summary's guidance of such a run is this same advice, so the one
	// warning line stands for both.
	if d.ResultState != nil && *d.ResultState == api.ApprovalResultStateUncertain {
		fmt.Fprintln(w, "Warning:      "+uncertainAdvice)
	} else if waits {
		fmt.Fprintln(w, "Next step:    "+stepWaitsHint)
	} else if o.Guidance != nil && *o.Guidance != "" {
		fmt.Fprintf(w, "Next step:    %s\n", output.SafeText(*o.Guidance))
	}
	if o.AuditId != nil {
		fmt.Fprintf(w, "Run audit:    %s (meho audit show %s)\n", o.AuditId.String(), o.AuditId.String())
	}
}

// runAwaitingApproval is the result status of a run in which a step
// made an approval request of its own.
const runAwaitingApproval = "awaiting_approval"

// stepWaitsHint says where to find the request a step of the run made.
const stepWaitsHint = "open the request of that step to see where it is. Find it with: meho approvals list --status all"

// viewRunLabel is runStateLabel for a request, with "step-asked" for a
// run in which a step asked for its own approval.
func viewRunLabel(d *api.ApprovalRequestView) string {
	if waitsForStepApproval(d) {
		return "step-asked"
	}
	return runStateLabel(d.ResultState)
}

// waitsForStepApproval says whether, in the run of an approved request,
// a step asked for its own approval. The stored state is "failed", but
// nothing failed.
func waitsForStepApproval(d *api.ApprovalRequestView) bool {
	return d.ResultState != nil && *d.ResultState == api.ApprovalResultStateFailed &&
		d.ResumeOutcome != nil && d.ResumeOutcome.ResultStatus != nil &&
		*d.ResumeOutcome.ResultStatus == runAwaitingApproval
}

// printResultHint names the command that prints the output of a run
// that is done (#5313). Only the sender can read it.
func printResultHint(w io.Writer, d *api.ApprovalRequestView) {
	if d.ResultState == nil {
		return
	}
	switch *d.ResultState {
	case api.ApprovalResultStateExecuted, api.ApprovalResultStateFailed, api.ApprovalResultStateUncertain:
		fmt.Fprintf(w, "Run output:   meho approvals result %s (only the sender can read it)\n", d.Id.String())
	}
}

// uncertainOutcome is the execution_outcome the backplane answers when it
// does not know if an approved change happened (#5025).
const uncertainOutcome = "uncertain"

// uncertainAdvice is the one piece of advice for such a run.
const uncertainAdvice = "MEHO does not know if the change happened. Do not run it again. Check the target first."

// runStateLabel turns the run state of an approved request into one short
// word (one word, so the list table still splits on spaces). "-" when there
// is no run state (the request is not approved). "started" means a run
// began but stored no result yet: it may still be running.
func runStateLabel(s *api.ApprovalResultState) string {
	if s == nil {
		return "-"
	}
	switch *s {
	case api.ApprovalResultStateNotStarted:
		return "not-run"
	case api.ApprovalResultStateStarted:
		return "started"
	case api.ApprovalResultStateExecuted:
		return "ok"
	case api.ApprovalResultStateFailed:
		return "FAILED"
	case api.ApprovalResultStateUncertain:
		return "UNCERTAIN"
	default:
		return string(*s)
	}
}

// targetLabel renders a target for the detail view: the resolved name +
// product/version alongside the bare GUID (#3353), or the bare GUID alone
// when nothing resolved (fail-open). The GUID always rides along so the
// stable id stays directly reachable.
func targetLabel(id string, rc *api.ReviewerContextView) string {
	if rc == nil || rc.TargetName == nil || *rc.TargetName == "" {
		return output.SafeText(id)
	}
	label := *rc.TargetName
	if rc.TargetProduct != nil && *rc.TargetProduct != "" {
		if rc.TargetVersion != nil && *rc.TargetVersion != "" {
			label += fmt.Sprintf(" (%s %s)", *rc.TargetProduct, *rc.TargetVersion)
		} else {
			label += fmt.Sprintf(" (%s)", *rc.TargetProduct)
		}
	}
	return output.SafeText(fmt.Sprintf("%s [%s]", label, id))
}
