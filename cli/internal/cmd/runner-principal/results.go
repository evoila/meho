// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package runnerprincipal

import (
	"context"
	"fmt"
	"io"
	"net/http"

	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/backplane"
	"github.com/evoila/meho/cli/internal/output"
)

type resultsOptions struct {
	Name              string
	Check             string
	Limit             int
	Cursor            string
	JSONOut           bool
	BackplaneOverride string
}

// newResultsCmd returns the `meho runner-principal results <name>` command.
func newResultsCmd() *cobra.Command {
	var opts resultsOptions
	cmd := &cobra.Command{
		Use:   "results <name>",
		Short: "Show the last results one runner sent (operator)",
		Long: "results calls GET /api/v1/runner-principals/{name}/results and shows " +
			"the stored results of the runner, newest first.\n\n" +
			"RESULT is what the runner says about the call: `ok`, `refused` or " +
			"`error`. It is not the state of the check, and the answer of the " +
			"target is not shown. For the state and the value of a sensor, use " +
			"`meho sensor results <sensor_id>`.\n\n" +
			"--check keeps the results of one check (CHECK REF of `meho " +
			"runner-principal checks`). When there are older results, the output " +
			"ends with the --cursor for the next page. MEHO deletes old results " +
			"after some days. A name that is no runner of your tenant returns " +
			"404. Role: operator.",
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			opts.Name = args[0]
			return runResults(cmd, opts)
		},
	}
	cmd.Flags().StringVar(&opts.Check, "check", "",
		"show only the results of the check with this check ref")
	cmd.Flags().IntVar(&opts.Limit, "limit", 0,
		"max results per page (1..500, server default 50 when omitted)")
	cmd.Flags().StringVar(&opts.Cursor, "cursor", "",
		"where the next page starts (use the cursor the page before printed)")
	cmd.Flags().BoolVar(&opts.JSONOut, "json", false,
		"emit the raw {items, next_cursor} JSON instead of the human table")
	cmd.Flags().StringVar(&opts.BackplaneOverride, "backplane", "",
		"backplane URL (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

func runResults(cmd *cobra.Command, opts resultsOptions) error {
	if opts.Name == "" {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected("results requires a non-empty <name> argument"), opts.JSONOut)
	}
	if cmd.Flags().Changed("limit") && (opts.Limit < 1 || opts.Limit > 500) {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected(fmt.Sprintf("--limit must be between 1 and 500; got %d", opts.Limit)),
			opts.JSONOut)
	}
	backplaneURL, err := backplane.Resolve(opts.BackplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), opts.JSONOut)
	}
	resp, err := getResults(cmd.Context(), backplaneURL, opts)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, opts.JSONOut)
	}
	if resp.StatusCode() != http.StatusOK {
		return renderHTTPStatus(cmd, backplaneURL, resp.StatusCode(), resp.Body, opts.JSONOut)
	}
	// A body of null or {} parses too, but it has no items. An empty page has [].
	if resp.JSON200 == nil || resp.JSON200.Items == nil {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected("results: the answer of the server has no list of items"), opts.JSONOut)
	}
	if opts.JSONOut {
		return output.PrintJSON(cmd.OutOrStdout(), resp.JSON200)
	}
	printResultsTable(cmd.OutOrStdout(), resp.JSON200)
	return nil
}

func getResults(
	ctx context.Context,
	backplaneURL string,
	opts resultsOptions,
) (*api.ListResultsOfRunnerApiV1RunnerPrincipalsNameResultsGetResponse, error) {
	authed, err := newAuthedClient(ctx, backplaneURL)
	if err != nil {
		return nil, err
	}
	params := &api.ListResultsOfRunnerApiV1RunnerPrincipalsNameResultsGetParams{}
	if opts.Limit > 0 {
		params.Limit = &opts.Limit
	}
	if opts.Check != "" {
		params.CheckRef = &opts.Check
	}
	if opts.Cursor != "" {
		params.Cursor = &opts.Cursor
	}
	return retryOn401(ctx, authed,
		func(ctx context.Context) (*api.ListResultsOfRunnerApiV1RunnerPrincipalsNameResultsGetResponse, error) {
			return authed.ListResultsOfRunnerApiV1RunnerPrincipalsNameResultsGetWithResponse(ctx, opts.Name, params)
		},
		func(r *api.ListResultsOfRunnerApiV1RunnerPrincipalsNameResultsGetResponse) int { return r.StatusCode() },
	)
}

func printResultsTable(w io.Writer, r *api.RunnerResultListResponse) {
	if len(r.Items) == 0 {
		fmt.Fprintln(w, "no stored results")
		return
	}
	const row = "%-20s %-7s %-32s %-32s %-28s %s\n"
	fmt.Fprintf(w, row, "RECEIVED", "RESULT", "SENSOR", "OPERATION", "ERROR", "CHECK REF")
	for _, item := range r.Items {
		received := item.ReceivedAt
		fmt.Fprintf(w, row, timeCell(&received), item.Status, textCell(item.SensorName),
			safeCell(item.OpId), textCell(item.Error), safeCell(item.CheckRef))
	}
	if r.NextCursor != nil && *r.NextCursor != "" {
		fmt.Fprintf(w, "older results: --cursor=%s\n", safeCell(*r.NextCursor))
	}
}
