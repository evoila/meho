// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package runnerprincipal

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
	"unicode"

	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/backplane"
	"github.com/evoila/meho/cli/internal/output"
)

// checksPageSize is the largest page the server gives.
const checksPageSize = 500

// newChecksCmd returns the `meho runner-principal checks <name>` command.
func newChecksCmd() *cobra.Command {
	var (
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "checks <name>",
		Short: "List the checks one runner runs (operator)",
		Long: "checks calls GET /api/v1/runner-principals/{name}/checks and lists " +
			"every check of the runner: first the items of its hand-written list, " +
			"then the sensors created with `meho sensor create --runner <name>`, " +
			"by name. It reads all pages.\n\n" +
			"EVERY is the interval of a sensor. A list item shows `loop`: the " +
			"runner runs it each time it asks for its list. A paused sensor is " +
			"listed and does not run. A name that is no runner of your tenant " +
			"returns 404. Role: operator.",
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runChecks(cmd, args[0], jsonOut, backplaneOverride)
		},
	}
	cmd.Flags().BoolVar(&jsonOut, "json", false,
		"emit the checks as JSON ({items, next_cursor}) instead of the human table")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

func runChecks(cmd *cobra.Command, name string, jsonOut bool, backplaneOverride string) error {
	if name == "" {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected("checks requires a non-empty <name> argument"), jsonOut)
	}
	backplaneURL, err := backplane.Resolve(backplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), jsonOut)
	}
	limit := checksPageSize
	params := &api.ListChecksOfRunnerApiV1RunnerPrincipalsNameChecksGetParams{Limit: &limit}
	all := &api.RunnerCheckListResponse{Items: []api.RunnerCheckRead{}}
	seen := map[string]bool{}
	for {
		resp, err := getChecks(cmd.Context(), backplaneURL, name, params)
		if err != nil {
			return renderRequestError(cmd, backplaneURL, err, jsonOut)
		}
		if resp.StatusCode() != http.StatusOK {
			return renderHTTPStatus(cmd, backplaneURL, resp.StatusCode(), resp.Body, jsonOut)
		}
		// A body of null or {} parses too, but it has no items. An empty page has [].
		if resp.JSON200 == nil || resp.JSON200.Items == nil {
			return output.RenderError(cmd.ErrOrStderr(),
				output.Unexpected("checks: the answer of the server has no list of items"), jsonOut)
		}
		all.Items = append(all.Items, resp.JSON200.Items...)
		next := resp.JSON200.NextCursor
		if next == nil || *next == "" {
			break
		}
		if seen[*next] {
			return output.RenderError(cmd.ErrOrStderr(),
				output.Unexpected("checks: the server gave the same page cursor twice, so the list is not complete"),
				jsonOut)
		}
		seen[*next] = true
		params.Cursor = next
	}
	if jsonOut {
		return output.PrintJSON(cmd.OutOrStdout(), all)
	}
	printChecksTable(cmd.OutOrStdout(), all.Items)
	return nil
}

func getChecks(
	ctx context.Context,
	backplaneURL, name string,
	params *api.ListChecksOfRunnerApiV1RunnerPrincipalsNameChecksGetParams,
) (*api.ListChecksOfRunnerApiV1RunnerPrincipalsNameChecksGetResponse, error) {
	authed, err := newAuthedClient(ctx, backplaneURL)
	if err != nil {
		return nil, err
	}
	return retryOn401(ctx, authed,
		func(ctx context.Context) (*api.ListChecksOfRunnerApiV1RunnerPrincipalsNameChecksGetResponse, error) {
			return authed.ListChecksOfRunnerApiV1RunnerPrincipalsNameChecksGetWithResponse(ctx, name, params)
		},
		func(r *api.ListChecksOfRunnerApiV1RunnerPrincipalsNameChecksGetResponse) int { return r.StatusCode() },
	)
}

func printChecksTable(w io.Writer, checks []api.RunnerCheckRead) {
	if len(checks) == 0 {
		fmt.Fprintln(w, "this runner has no checks")
		return
	}
	const row = "%-6s %-32s %-24s %-32s %-14s %-7s %-9s %-20s %s\n"
	fmt.Fprintf(w, row, "SOURCE", "NAME", "TARGET", "OPERATION", "EVERY", "STATUS", "STATE", "LAST RUN", "CHECK REF")
	for _, c := range checks {
		state := "-"
		if c.LastState != nil {
			state = string(*c.LastState)
		}
		fmt.Fprintf(w, row, c.Source, textCell(c.Name), textCell(c.TargetName), safeCell(c.OpId),
			everyText(c), c.Status, state, timeCell(c.LastEvaluatedAt), safeCell(c.CheckRef))
	}
}

// everyText says how often the runner runs the check.
func everyText(c api.RunnerCheckRead) string {
	switch {
	case c.IntervalSeconds != nil:
		return fmt.Sprintf("%ds", *c.IntervalSeconds)
	case c.CronExpr != nil:
		return "cron " + safeCell(*c.CronExpr)
	case c.Source == "list":
		return "loop"
	default:
		return "-"
	}
}

// textCell renders an optional stored text, or "-" when it is missing.
func textCell(v *string) string {
	if v == nil || *v == "" {
		return "-"
	}
	return safeCell(*v)
}

// timeCell renders a time in UTC, or "-" when it is missing.
func timeCell(v *time.Time) string {
	if v == nil {
		return "-"
	}
	return v.UTC().Format("2006-01-02T15:04:05Z")
}

// safeCell replaces control characters, so a stored text cannot change the
// terminal or break a table row. The --json output keeps the text as it is.
func safeCell(s string) string {
	return strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return '\uFFFD'
		}
		return r
	}, s)
}
