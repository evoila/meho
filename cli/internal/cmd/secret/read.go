// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package secret

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"strings"

	"github.com/google/uuid"
	"github.com/spf13/cobra"
	"golang.org/x/term"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/dispatch"
	"github.com/evoila/meho/cli/internal/output"
)

// opKVRead is the canonical op_id `meho secret read` dispatches. It is
// the same audited KV-v2 read op `meho vault kv read` uses (registered
// by G3.3-T1 #545); `read` reuses it verbatim so the credential access
// lands on the standard /api/v1/operations/call audit row rather than a
// local, un-audited Vault read (#2146).
const opKVRead = "vault.kv.read"

// vaultConnectorID is the connector_id the KV-v2 read op is registered
// against. `secret read` dispatches this op against `vault-1.x`, NOT the
// package's own `secret-broker-1.x` (which `secret move` uses) — the read
// is a thin client-side wrapper over the existing Vault read, deliberately
// with no new broker op (see #2146 "Out of scope"). A package-local
// dispatch.New is bound here because the cmd/* packages can't import one
// another (import cycle), so the vault package's `conn` isn't reachable.
const vaultConnectorID = "vault-1.x"

// vaultConn binds the KV read op's connector_id to the shared dispatch
// core, separate from this package's secret-broker `conn`.
var vaultConn = dispatch.New(vaultConnectorID)

// stdoutIsTTY is the injectable seam test code uses to fake the presence
// (or absence) of a real terminal on stdout. The default implementation
// interrogates os.Stdout's file descriptor via golang.org/x/term, the
// canonical Go answer for "is this an interactive shell?"
// (devops_best_practices.md §CLI conventions: raw machine-readable output
// only when piped, never onto a live terminal). It mirrors the stdinIsTTY
// seam in cli/internal/cmd/runbook/runbook.go, but guards stdout because
// this verb's contract is "pipe-only": a raw secret must never hit a
// terminal.
var stdoutIsTTY = defaultStdoutIsTTY

// defaultStdoutIsTTY returns true when stdout is a real terminal. The
// indirection through a named function (not a literal in the stdoutIsTTY
// var initializer) lets tests reset the var to production behaviour after
// overriding it.
func defaultStdoutIsTTY() bool {
	return term.IsTerminal(int(os.Stdout.Fd()))
}

// newReadCmd returns the `meho secret read` command. It sends the audited
// vault.kv.read op with reveal_secret; MEHO shows secret values only in the
// web console, so the answer is one sentence and the link to the console,
// printed on stderr, and the command writes no value.
func newReadCmd() *cobra.Command {
	var (
		targetName        string
		field             string
		backplaneOverride string
		approvalID        string
	)
	cmd := &cobra.Command{
		Use:   "read <mount> <path> | read --approval <id>",
		Short: "Print the web console link for a secret field (writes no value)",
		Long: "read sends the audited op_id=\"vault.kv.read\" with reveal_secret\n" +
			"to connector_id=\"vault-1.x\" (the same op `meho vault kv read` uses).\n" +
			"MEHO shows secret values only in the web console, so the read does\n" +
			"not run: the command writes no value, prints one sentence and the\n" +
			"link to the web console on stderr, and exits 1. The person opens\n" +
			"the link and sees the value there.\n\n" +
			"The command refuses to start when stdout is a real terminal, and\n" +
			"every message goes to stderr; stdout stays empty.\n\n" +
			"MEHO shows secret values only in the web console. With\n" +
			"`--approval <id>` the command writes no value: it prints one\n" +
			"sentence and the link to the value page of the request in the web\n" +
			"console on stderr, and exits 4. Nothing runs and the approval stays\n" +
			"usable: the person who sent the request sees the value on that page.\n\n" +
			"Exit codes mirror meho operation call: 0=ok, 1=error/denied,\n" +
			"2=auth_expired, 3=unreachable, 4=unexpected or still waiting,\n" +
			"5=not the person who sent the request.",
		Example: "  meho secret read --target vault-lab secret app/db --field password > /dev/null",
		Args: func(cmd *cobra.Command, args []string) error {
			if approvalID != "" {
				return cobra.NoArgs(cmd, args)
			}
			return cobra.ExactArgs(2)(cmd, args)
		},
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			if approvalID != "" {
				return runReadApproved(cmd, approvalID, backplaneOverride)
			}
			return runRead(cmd, targetName, args[0], args[1], backplaneOverride)
		},
	}
	cmd.Flags().StringVar(&targetName, "target", "",
		"Vault target slug to dispatch against (resolved server-side)")
	cmd.Flags().StringVar(&field, "field", "",
		"key within the secret's data map (required); no value is written")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL (defaults to the URL from the most recent `meho login`)")
	cmd.Flags().StringVar(&approvalID, "approval", "",
		"id of an approved read request: prints the link to its value page in the web console; writes no value")
	if err := cmd.MarkFlagRequired("field"); err != nil {
		panic(err) // programmer error: the flag is defined directly above
	}
	return cmd
}

// runRead resolves the backplane, refuses on a TTY, dispatches the
// audited vault.kv.read op, and writes the extracted raw field value to
// stdout. Every error path writes to stderr only and leaves stdout empty.
//
// The --json envelope path secret move offers is deliberately absent: this
// verb's whole contract is a bare value on stdout. An operator who wants
// the envelope uses `meho vault kv read --json`.
func runRead(
	cmd *cobra.Command,
	targetName, mount, path, backplaneOverride string,
) error {
	// Guardrail 1 — pipe-only. Refuse before dispatching so a
	// fat-fingered interactive invocation never even fetches the
	// credential, let alone prints it. The refusal is a plain stderr line
	// (never --json — this verb has no --json surface) and exits non-zero
	// with nothing on stdout.
	if stdoutIsTTY() {
		return output.RenderError(cmd.ErrOrStderr(), output.Unexpected(
			"refusing to write a raw secret to a terminal; `meho secret read` is "+
				"pipe-only — redirect or pipe stdout (e.g. `$(meho secret read …)`)",
		), false)
	}

	backplaneURL, err := resolveBackplane(backplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), classifyBackplaneError(err), false)
	}

	// mount + path, plus reveal_secret: the read asks for the values, so
	// the backplane answers with the console link. The dispatcher strips
	// reveal_secret before validating against the op schema and stamps
	// the reveal on the audit row.
	params := map[string]any{"mount": mount, "path": path, "reveal_secret": true}
	r, err := vaultConn.Call(cmd.Context(), backplaneURL, opKVRead, targetName, params)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, false)
	}

	if r.Status != "ok" {
		return renderNonOKToStderr(cmd, r)
	}
	query := url.Values{"connector_id": {vaultConnectorID}, "op": {opKVRead}}
	if targetName != "" {
		query.Set("target", targetName)
	}
	printConsoleLink(cmd, consoleBase(backplaneURL)+"/ui/operations?"+query.Encode())
	return dispatch.ErrOpError
}

// consoleOnlyText is the sentence the backplane sends with the console link.
const consoleOnlyText = "MEHO shows secret values only in the web console. " +
	"A person opens this link, runs the read there and sees the value:"

// printConsoleLink writes the sentence and link on stderr. The command
// writes no value: an answer that holds one is thrown away, also when a
// backplane sends it.
func printConsoleLink(cmd *cobra.Command, link string) {
	fmt.Fprintf(cmd.ErrOrStderr(), "meho: %s %s\n", consoleOnlyText, link)
}

// consoleBase is the backplane URL without a trailing slash.
func consoleBase(backplaneURL string) string {
	return strings.TrimRight(backplaneURL, "/")
}

// renderNonOKToStderr surfaces a non-ok dispatch result on stderr and
// returns the matching exit code, without ever touching stdout. It reuses
// the shared PrintGeneric envelope renderer (which already knows the
// awaiting_approval + error/denied shapes) but pins its writer to stderr,
// then maps the status to an exit code the same way dispatch.Render does.
func renderNonOKToStderr(cmd *cobra.Command, r *dispatch.CallResult) error {
	if r.Status == dispatch.StatusAwaitingApproval {
		// A read that waits for approval writes no value and exits
		// non-zero. After the approval, the person who asked sees the
		// value on the value page in the web console.
		fmt.Fprintf(cmd.ErrOrStderr(),
			"meho: read parked at status=%s; no value written (%s)\n",
			r.Status, dispatch.ParkedHint)
		if id := dispatch.ParkedApprovalID(r.Extras); id != "" {
			fmt.Fprintf(cmd.ErrOrStderr(),
				"meho: after the approval, the person who asked sees the value on "+
					"the value page in the web console: /ui/secret-values/%s\n", output.SafeText(id))
		}
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected("read dispatch parked awaiting approval; no value available"), false)
	}
	vaultConn.PrintGeneric(cmd.ErrOrStderr(), opKVRead, r)
	// error / denied / rate_limited / not_found → exit 1 via the shared
	// sentinel; any other status is one this CLI does not know (likely a
	// newer backplane) → exit 4.
	switch r.Status {
	case "error", "denied", dispatch.StatusRateLimited, dispatch.StatusNotFound:
		return dispatch.ErrOpError
	default:
		return output.RenderError(cmd.ErrOrStderr(), dispatch.UnknownStatusError(r.Status), false)
	}
}

// runReadApproved calls POST /api/v1/approvals/{id}/reveal for an approved
// read request. The backplane answers 409 reveal_console_only with one
// sentence and the link to the value page in the web console, so the
// command writes no value and prints that answer on stderr. The pipe-only
// guard and the stdout/stderr split are the same as runRead.
func runReadApproved(cmd *cobra.Command, idArg, backplaneOverride string) error {
	if stdoutIsTTY() {
		return output.RenderError(cmd.ErrOrStderr(), output.Unexpected(
			"refusing to write a raw secret to a terminal; `meho secret read` is "+
				"pipe-only — redirect or pipe stdout (e.g. `$(meho secret read …)`)",
		), false)
	}
	requestID, err := uuid.Parse(idArg)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected(fmt.Sprintf("--approval %q is not a request id: %v", idArg, err)), false)
	}
	backplaneURL, err := resolveBackplane(backplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), classifyBackplaneError(err), false)
	}
	client, err := api.NewAuthedClient(cmd.Context(), backplaneURL, api.AuthedClientOptions{})
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, false)
	}
	view, err := fetchApprovedReveal(cmd.Context(), client, requestID)
	if err != nil {
		var apiErr *dispatch.APIResponseError
		if errors.As(err, &apiErr) {
			switch apiErr.StatusCode {
			case http.StatusForbidden:
				return output.RenderError(cmd.ErrOrStderr(), output.InsufficientRole(
					"not_request_owner: only the person who sent this request can read its value"), false)
			case http.StatusConflict:
				return output.RenderError(cmd.ErrOrStderr(), output.Unexpected(
					"no value: "+revealRefusal(apiErr.Body)), false)
			}
		}
		return renderRequestError(cmd, backplaneURL, err, false)
	}
	r, serr := approvedReadResult(view)
	if serr != nil {
		return output.RenderError(cmd.ErrOrStderr(), serr, false)
	}
	if r.Status != "ok" {
		return renderNonOKToStderr(cmd, r)
	}
	printConsoleLink(cmd, consoleBase(backplaneURL)+"/ui/secret-values/"+requestID.String())
	return output.RenderError(cmd.ErrOrStderr(), output.Unexpected("no value written"), false)
}

// statusTokenExpired is HTTP 401: the stored token has expired, so the
// call is retried once after a refresh.
const statusTokenExpired = 401

// fetchApprovedReveal calls POST /api/v1/approvals/{id}/reveal with one
// retry after a token refresh. A non-2xx answer comes back as a
// structured error, so the caller never mistakes it for a result.
func fetchApprovedReveal(
	ctx context.Context, client *api.AuthedClient, requestID uuid.UUID,
) (*api.ApprovalRevealResult, error) {
	resp, err := client.RevealApprovedRequestApiV1ApprovalsRequestIdRevealPostWithResponse(ctx, requestID, nil)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode() == statusTokenExpired {
		if rerr := client.Refresh(ctx); rerr != nil {
			return nil, rerr
		}
		resp, err = client.RevealApprovedRequestApiV1ApprovalsRequestIdRevealPostWithResponse(ctx, requestID, nil)
		if err != nil {
			return nil, err
		}
	}
	if resp.StatusCode() < 200 || resp.StatusCode() >= 300 || resp.JSON200 == nil {
		return nil, &dispatch.APIResponseError{StatusCode: resp.StatusCode(), Body: string(resp.Body)}
	}
	return resp.JSON200, nil
}

// revealRefusal is the plain reason of a refused fetch: the "detail" of
// the 409 answer ("reveal_<code>: <message>"), or the raw body.
func revealRefusal(body string) string {
	var parsed struct {
		Detail string `json:"detail"`
	}
	if err := json.Unmarshal([]byte(body), &parsed); err == nil && parsed.Detail != "" {
		return parsed.Detail
	}
	return body
}

// approvedReadResult turns the answer of the reveal route into the read
// result. It fails when the request is not a vault.kv.read.
func approvedReadResult(v *api.ApprovalRevealResult) (*dispatch.CallResult, *output.StructuredError) {
	raw, err := json.Marshal(v)
	if err != nil {
		return nil, output.Unexpected(fmt.Sprintf("encode reveal result: %v", err))
	}
	var r dispatch.CallResult
	if err := json.Unmarshal(raw, &r); err != nil {
		return nil, output.Unexpected(fmt.Sprintf("decode reveal result: %v", err))
	}
	if r.OpID != opKVRead {
		return nil, output.Unexpected(fmt.Sprintf(
			"request %s is not a secret read (op_id=%q)", v.ApprovalRequestId, r.OpID))
	}
	return &r, nil
}
