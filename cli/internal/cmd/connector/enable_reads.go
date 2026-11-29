// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"context"
	"encoding/json"
	"net/http"

	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/output"
)

// errCodeReadsByVerbRetired is the error code of the refused
// `enable-reads`: MEHO no longer switches on reads by the HTTP verb.
const errCodeReadsByVerbRetired = "reads_by_verb_retired"

// newEnableReadsCmd returns the `meho connector enable-reads` command.
//
// The backplane refuses it (410): MEHO no longer switches on reads by
// the HTTP verb. The command shows the refusal and exits non-zero. The
// backplane writes one refused audit row.
func newEnableReadsCmd() *cobra.Command {
	var (
		confirmFlag       bool
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "enable-reads <connector_id>",
		Short: "Refused: MEHO no longer switches on reads by the HTTP verb",
		Long: "enable-reads calls POST /api/v1/connectors/<connector_id>/enable-reads,\n" +
			"and MEHO refuses it: MEHO no longer decides by the HTTP verb.\n\n" +
			"Confirm the attributes of each group first (`meho connector\n" +
			"confirm-group`), then switch on the connector (`meho connector\n" +
			"enable`) or one operation (`meho connector edit-op --enable`).\n\n" +
			"--confirm is accepted and does nothing.\n\n" +
			"Role: tenant_admin.",
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runEnableReads(cmd, args[0], jsonOut, backplaneOverride)
		},
	}
	cmd.Flags().BoolVar(&confirmFlag, "confirm", false, "accepted and not used")
	cmd.Flags().BoolVar(&jsonOut, "json", false,
		"emit machine-readable JSON to stderr instead of the human text")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL to query (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

func runEnableReads(cmd *cobra.Command, connectorID string, jsonOut bool, backplaneOverride string) error {
	backplaneURL, err := resolveBackplane(backplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), classifyBackplaneError(err), jsonOut)
	}
	status, body, err := postEnableReads(cmd.Context(), backplaneURL, connectorID)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, jsonOut)
	}
	if status == http.StatusGone {
		return output.RenderError(cmd.ErrOrStderr(),
			&output.StructuredError{
				Code:   errCodeReadsByVerbRetired,
				Detail: refusalDetail(body),
				Exit:   output.ExitUnexpected,
			},
			jsonOut,
		)
	}
	return renderHTTPStatus(cmd, backplaneURL, status, body, jsonOut)
}

// refusalDetail returns the backplane's refusal text from a 410 body.
func refusalDetail(body []byte) string {
	var envelope struct {
		Detail string `json:"detail"`
	}
	if err := json.Unmarshal(body, &envelope); err != nil || envelope.Detail == "" {
		return "MEHO no longer decides by the HTTP verb. Confirm the attributes of the group first (`meho connector confirm-group`)."
	}
	return envelope.Detail
}

// postEnableReads calls the refused route with a one-shot 401-retry and
// returns its status and body.
func postEnableReads(ctx context.Context, backplaneURL, connectorID string) (int, []byte, error) {
	authed, err := newAuthedClient(ctx, backplaneURL)
	if err != nil {
		return 0, nil, err
	}
	resp, err := retryOn401(ctx, authed,
		func(ctx context.Context) (*api.EnableReadsEndpointApiV1ConnectorsConnectorIdEnableReadsPostResponse, error) {
			return authed.EnableReadsEndpointApiV1ConnectorsConnectorIdEnableReadsPostWithResponse(
				ctx,
				connectorID,
				&api.EnableReadsEndpointApiV1ConnectorsConnectorIdEnableReadsPostParams{},
			)
		},
		func(r *api.EnableReadsEndpointApiV1ConnectorsConnectorIdEnableReadsPostResponse) int {
			return r.StatusCode()
		},
	)
	if err != nil {
		return 0, nil, err
	}
	return resp.StatusCode(), resp.Body, nil
}
