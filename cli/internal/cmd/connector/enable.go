// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"

	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/output"
)

// transitionResult is the synthetic --json envelope the enable /
// disable / delete verbs render to operators. The underlying T6
// routes return HTTP 204 No Content (see api/v1/connectors_ingest.py),
// so there is no canonical wire response to mirror. The envelope
// captures the connector_id the operator targeted plus the verb's
// post-condition (action="enabled"|"disabled"|"deleted") so downstream
// tooling piping to jq sees a structured artifact. AuditID is the id
// the backplane sent in the Meho-Audit-Id header (#4976); it is null
// when the backplane sent none (an older backplane).
type transitionResult struct {
	ConnectorID string  `json:"connector_id"`
	Action      string  `json:"action"`
	AuditID     *string `json:"audit_id"`
}

// transitionVerb selects which typed-client endpoint a transition
// command routes through. The three endpoints share signature shape
// (path-templated connector_id, empty params, 204 success) so the
// shared transition machinery dispatches on the verb name without
// duplicating the call site.
type transitionVerb string

const (
	verbEnable  transitionVerb = "enable"
	verbDisable transitionVerb = "disable"
	verbDelete  transitionVerb = "delete"
)

// newEnableCmd returns the `meho connector enable` command.
//
// CLI shape:
//
//	meho connector enable <connector_id> [--confirm] [--json] [--backplane <url>]
//
// Hits POST /api/v1/connectors/<connector_id>/enable. Without
// --confirm, the verb prompts on stdin for "y/yes"; --confirm skips
// the prompt for scripted use. tenant_admin role required.
func newEnableCmd() *cobra.Command {
	return newTransitionCmd(transitionParams{
		Verb:            verbEnable,
		Short:           "Flip a staged or disabled connector to enabled (operations dispatchable)",
		Action:          "enabled",
		ConfirmQuestion: "Enable connector %s — all ops with is_enabled=true become dispatchable. Continue?",
	})
}

// newDisableCmd is filed alongside enable because both verbs share
// the same flag set, run shape, and rendering. The only differences
// are the URL suffix and the prompt prose.
func newDisableCmd() *cobra.Command {
	return newTransitionCmd(transitionParams{
		Verb:            verbDisable,
		Short:           "Flip an enabled connector back to disabled (rollback; per-op overrides preserved)",
		Action:          "disabled",
		ConfirmQuestion: "Disable connector %s — operations become non-dispatchable. Per-op overrides preserved. Continue?",
	})
}

type transitionParams struct {
	Verb            transitionVerb
	Short           string
	Action          string
	ConfirmQuestion string
	// Long replaces the default enable / disable help text when set.
	// The delete verb needs its own: it calls a DELETE route and a
	// repeat call answers 404 instead of the current state.
	Long string
}

func newTransitionCmd(p transitionParams) *cobra.Command {
	var (
		confirmFlag       bool
		jsonOut           bool
		backplaneOverride string
	)
	long := p.Long
	if long == "" {
		long = fmt.Sprintf("%s calls POST /api/v1/connectors/<connector_id>/%s.\n\n"+
			"The route is idempotent: calling it against an already-%s connector\n"+
			"returns the current state without re-running the transition.\n\n"+
			"Without --confirm, the verb prompts on stdin for confirmation;\n"+
			"--confirm skips the prompt for scripted use (CI pipelines, etc.).\n\n"+
			"Role: tenant_admin.",
			p.Verb, p.Verb, p.Action,
		)
	}
	cmd := &cobra.Command{
		Use:           string(p.Verb) + " <connector_id>",
		Short:         p.Short,
		Long:          long,
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runTransition(cmd, p, transitionOptions{
				ConnectorID:       args[0],
				Confirm:           confirmFlag,
				JSONOut:           jsonOut,
				BackplaneOverride: backplaneOverride,
			})
		},
	}
	cmd.Flags().BoolVar(&confirmFlag, "confirm", false,
		"skip the interactive confirmation prompt")
	cmd.Flags().BoolVar(&jsonOut, "json", false,
		"emit machine-readable JSON to stdout instead of the human summary")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL to query (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

type transitionOptions struct {
	ConnectorID       string
	Confirm           bool
	JSONOut           bool
	BackplaneOverride string
}

func runTransition(cmd *cobra.Command, p transitionParams, opts transitionOptions) error {
	// Prompt before resolving the backplane so the operator's only
	// interaction is the confirmation — if they hit 'n', they
	// haven't made a network call yet.
	if !opts.Confirm {
		prompt := fmt.Sprintf(p.ConfirmQuestion, opts.ConnectorID)
		if !confirm(cmd, prompt) {
			fmt.Fprintln(cmd.OutOrStdout(), "Aborted.")
			return errTransitionAborted
		}
	}
	backplaneURL, err := resolveBackplane(opts.BackplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), classifyBackplaneError(err), opts.JSONOut)
	}
	auditID, err := postTransition(cmd.Context(), backplaneURL, p.Verb, opts.ConnectorID)
	if err != nil {
		var waiting *enableWaiting
		if errors.As(err, &waiting) {
			return printEnableWaiting(cmd, opts.ConnectorID, waiting, opts.JSONOut)
		}
		var he *httpResponseError
		if errors.As(err, &he) {
			return renderHTTPStatus(cmd, backplaneURL, he.statusCode, he.body, opts.JSONOut)
		}
		return renderRequestError(cmd, backplaneURL, err, opts.JSONOut)
	}
	result := transitionResult{ConnectorID: opts.ConnectorID, Action: p.Action, AuditID: auditID}
	if opts.JSONOut {
		return output.PrintJSON(cmd.OutOrStdout(), result)
	}
	printTransitionResult(cmd.OutOrStdout(), string(p.Verb), result)
	return nil
}

// postTransition drives the typed-client enable / disable / delete
// endpoint with a one-shot 401-retry. All three routes return HTTP
// 204 No Content on success. An enable that waits for approval (202)
// surfaces as *enableWaiting; non-2xx surfaces as *httpResponseError
// for the caller to route through renderHTTPStatus. On success it
// returns the audit id from the Meho-Audit-Id header (nil when the
// backplane sent none). The verb selector
// picks which generated `*WithResponse` method to invoke — the routes
// share signature shape, so dispatching here keeps the call sites in
// one place.
func postTransition(
	ctx context.Context,
	backplaneURL string,
	verb transitionVerb,
	connectorID string,
) (*string, error) {
	authed, err := newAuthedClient(ctx, backplaneURL)
	if err != nil {
		return nil, err
	}
	switch verb {
	case verbEnable:
		resp, rerr := retryOn401(ctx, authed,
			func(ctx context.Context) (*api.EnableEndpointApiV1ConnectorsConnectorIdEnablePostResponse, error) {
				return authed.EnableEndpointApiV1ConnectorsConnectorIdEnablePostWithResponse(
					ctx,
					connectorID,
					&api.EnableEndpointApiV1ConnectorsConnectorIdEnablePostParams{},
				)
			},
			func(r *api.EnableEndpointApiV1ConnectorsConnectorIdEnablePostResponse) int {
				return r.StatusCode()
			},
		)
		if rerr != nil {
			return nil, rerr
		}
		if resp.StatusCode() == http.StatusAccepted {
			if waiting := decodePolicyEditWaiting(resp.Body); waiting != nil {
				return nil, &enableWaiting{waiting: waiting}
			}
		}
		if resp.StatusCode() != http.StatusNoContent {
			return nil, &httpResponseError{statusCode: resp.StatusCode(), body: resp.Body}
		}
		return output.AuditIDFromResponse(resp.HTTPResponse), nil
	case verbDisable:
		resp, rerr := retryOn401(ctx, authed,
			func(ctx context.Context) (*api.DisableEndpointApiV1ConnectorsConnectorIdDisablePostResponse, error) {
				return authed.DisableEndpointApiV1ConnectorsConnectorIdDisablePostWithResponse(
					ctx,
					connectorID,
					&api.DisableEndpointApiV1ConnectorsConnectorIdDisablePostParams{},
				)
			},
			func(r *api.DisableEndpointApiV1ConnectorsConnectorIdDisablePostResponse) int {
				return r.StatusCode()
			},
		)
		if rerr != nil {
			return nil, rerr
		}
		if resp.StatusCode() != http.StatusNoContent {
			return nil, &httpResponseError{statusCode: resp.StatusCode(), body: resp.Body}
		}
		return output.AuditIDFromResponse(resp.HTTPResponse), nil
	case verbDelete:
		resp, rerr := retryOn401(ctx, authed,
			func(ctx context.Context) (*api.DeleteEndpointApiV1ConnectorsConnectorIdDeleteResponse, error) {
				return authed.DeleteEndpointApiV1ConnectorsConnectorIdDeleteWithResponse(
					ctx,
					connectorID,
					&api.DeleteEndpointApiV1ConnectorsConnectorIdDeleteParams{},
				)
			},
			func(r *api.DeleteEndpointApiV1ConnectorsConnectorIdDeleteResponse) int {
				return r.StatusCode()
			},
		)
		if rerr != nil {
			return nil, rerr
		}
		if resp.StatusCode() != http.StatusNoContent {
			return nil, &httpResponseError{statusCode: resp.StatusCode(), body: resp.Body}
		}
		return output.AuditIDFromResponse(resp.HTTPResponse), nil
	default:
		// Defensive: the only constructors that build a
		// transitionParams hard-code verbEnable / verbDisable /
		// verbDelete, so reaching here means a future maintainer added
		// a verb to the dispatch and forgot to update this switch.
		return nil, fmt.Errorf("unknown transition verb %q", verb)
	}
}

// errTransitionAborted is the sentinel returned when the operator
// answered "no" at the confirmation prompt. The cobra command has
// SilenceErrors=true so the empty Error() doesn't double-print
// after the explicit "Aborted." line.
var errTransitionAborted = &silentTransitionError{}

type silentTransitionError struct{}

func (silentTransitionError) Error() string    { return "" }
func (s *silentTransitionError) ExitCode() int { return 1 }

func printTransitionResult(w io.Writer, verb string, r transitionResult) {
	fmt.Fprintf(w, "%s %s — %s (204 No Content)\n", verb, r.ConnectorID, r.Action)
	output.WriteAuditReceipt(w, r.AuditID)
}
