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

// newGroupsCmd returns the `meho connector groups` command.
//
// CLI shape:
//
//	meho connector groups [connector_id] [--unconfirmed] [--json] [--backplane <url>]
//
// Hits GET /api/v1/connectors/imported-groups. One row per group that
// holds an imported operation, with its confirmation and its counts.
// operator role suffices (read-only).
func newGroupsCmd() *cobra.Command {
	var (
		unconfirmed       bool
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "groups [connector_id]",
		Short: "List the groups with imported operations and which ones still wait",
		Long: "groups calls GET /api/v1/connectors/imported-groups.\n\n" +
			"It lists every group that holds an operation imported from a vendor\n" +
			"API file, for all connectors you may read. Each row shows who\n" +
			"confirmed the group's attributes and when, and three counts:\n" +
			"the imported operations, the ones switched on, and the ones whose\n" +
			"stored attributes are empty (UNDECLARED). Every call of an\n" +
			"operation with empty attributes waits for a person.\n\n" +
			"Below the table, each connector shows its imported operations that\n" +
			"are in no group.\n\n" +
			"[connector_id] shows one connector. --unconfirmed shows only the\n" +
			"groups that still wait: no confirmation, or an operation with empty\n" +
			"attributes. Confirm a group with `meho connector confirm-group`.\n\n" +
			"Role: operator.",
		Args:          cobra.MaximumNArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			opts := groupsOptions{
				Unconfirmed:       unconfirmed,
				JSONOut:           jsonOut,
				BackplaneOverride: backplaneOverride,
			}
			if len(args) == 1 {
				opts.ConnectorID = args[0]
			}
			return runGroups(cmd, opts)
		},
	}
	cmd.Flags().BoolVar(&unconfirmed, "unconfirmed", false,
		"show only the groups that still wait for a confirmation")
	cmd.Flags().BoolVar(&jsonOut, "json", false,
		"emit machine-readable JSON to stdout instead of the human table")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL to query (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

type groupsOptions struct {
	ConnectorID       string
	Unconfirmed       bool
	JSONOut           bool
	BackplaneOverride string
}

func runGroups(cmd *cobra.Command, opts groupsOptions) error {
	backplaneURL, err := resolveBackplane(opts.BackplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), classifyBackplaneError(err), opts.JSONOut)
	}
	result, err := getImportedGroups(cmd.Context(), backplaneURL, opts)
	if err != nil {
		var he *httpResponseError
		if errors.As(err, &he) {
			return renderHTTPStatus(cmd, backplaneURL, he.statusCode, he.body, opts.JSONOut)
		}
		return renderRequestError(cmd, backplaneURL, err, opts.JSONOut)
	}
	if opts.JSONOut {
		return output.PrintJSON(cmd.OutOrStdout(), result)
	}
	printGroupsTable(cmd.OutOrStdout(), result)
	return nil
}

func getImportedGroups(
	ctx context.Context,
	backplaneURL string,
	opts groupsOptions,
) (*api.ImportedGroupsResponse, error) {
	authed, err := newAuthedClient(ctx, backplaneURL)
	if err != nil {
		return nil, err
	}
	params := &api.ListImportedGroupsEndpointApiV1ConnectorsImportedGroupsGetParams{}
	if opts.ConnectorID != "" {
		params.ConnectorId = &opts.ConnectorID
	}
	if opts.Unconfirmed {
		params.Unconfirmed = &opts.Unconfirmed
	}
	resp, err := retryOn401(ctx, authed,
		func(ctx context.Context) (*api.ListImportedGroupsEndpointApiV1ConnectorsImportedGroupsGetResponse, error) {
			return authed.ListImportedGroupsEndpointApiV1ConnectorsImportedGroupsGetWithResponse(ctx, params)
		},
		func(r *api.ListImportedGroupsEndpointApiV1ConnectorsImportedGroupsGetResponse) int {
			return r.StatusCode()
		},
	)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode() != http.StatusOK {
		return nil, &httpResponseError{statusCode: resp.StatusCode(), body: resp.Body}
	}
	if resp.JSON200 == nil {
		return nil, fmt.Errorf("groups returned HTTP 200 with no JSON body")
	}
	return resp.JSON200, nil
}

func printGroupsTable(w io.Writer, r *api.ImportedGroupsResponse) {
	fmt.Fprintf(w, "%d group(s) with imported operations\n", len(r.Items))
	if len(r.Items) > 0 {
		fmt.Fprintf(w, "%-28s %-8s %-20s %-9s %-24s %5s %7s %10s\n",
			"CONNECTOR", "SCOPE", "GROUP", "STATUS", "CONFIRMED", "OPS", "ENABLED", "UNDECLARED")
		for _, g := range r.Items {
			fmt.Fprintf(w, "%-28s %-8s %-20s %-9s %-24s %5d %7d %10d\n",
				truncate(g.ConnectorId, 28),
				g.Scope,
				truncate(g.GroupKey, 20),
				truncate(g.ReviewStatus, 9),
				truncate(confirmedCell(g), 24),
				g.ImportedOpCount,
				g.EnabledOpCount,
				g.UndeclaredOpCount,
			)
		}
	}
	for _, c := range r.Connectors {
		fmt.Fprintf(w, "%s (%s): %d imported operation(s) in no group\n",
			c.ConnectorId, c.Scope, c.UngroupedImportedOpCount)
	}
}

// confirmedCell is "no" for a group with no confirmation, else who
// confirmed it and the day.
func confirmedCell(g api.ImportedGroupRow) string {
	if g.AttributesConfirmedBy == nil {
		return "no"
	}
	if g.AttributesConfirmedAt == nil {
		return *g.AttributesConfirmedBy
	}
	return *g.AttributesConfirmedBy + " " + g.AttributesConfirmedAt.UTC().Format("2006-01-02")
}
