// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package targets

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"

	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/backplane"
	"github.com/evoila/meho/cli/internal/output"
)

// newListCmd returns the `meho targets list` command.
//
// CLI shape (matches issue #256 spec):
//
//	meho targets list \
//	  [--product P]                            # filter by product slug
//	  [--limit N]                              # 1..500, default 100
//	  [--cursor C]                             # keyset pagination cursor
//	  [--json]                                 # machine-readable output
//	  [--backplane <url>]                      # override the backplane URL
//
// Exit codes mirror sibling verbs:
//   - 0   targets listed cleanly (including the empty-tenant case)
//   - 2   auth_expired
//   - 3   unreachable
//   - 4   unexpected response shape
//   - 5   insufficient_role
func newListCmd() *cobra.Command {
	var (
		product           string
		unsafeNames       bool
		limit             int
		cursor            string
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "list",
		Short: "List targets in your tenant",
		Long: "list calls GET /api/v1/targets and renders the targets " +
			"registered in the operator's tenant. Optional --product " +
			"narrows by product slug (exact match). Optional --unsafe-names " +
			"lists only targets whose name, aliases, or secret_ref hold " +
			"characters outside the safe set. Results are keyset-" +
			"paginated by name; pass --cursor <last-name-seen> to fetch " +
			"the next page. --limit caps the page size (1..500, default " +
			"100). --json emits the raw API response so operators can " +
			"pipe into jq.",
		Args:          cobra.NoArgs,
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, _ []string) error {
			return runList(cmd, listOptions{
				Product:           product,
				UnsafeNames:       unsafeNames,
				Limit:             limit,
				Cursor:            cursor,
				JSONOut:           jsonOut,
				BackplaneOverride: backplaneOverride,
			})
		},
	}
	cmd.Flags().StringVarP(&product, "product", "p", "",
		"filter by product slug (exact match)")
	cmd.Flags().BoolVar(&unsafeNames, "unsafe-names", false,
		"list only targets whose name, aliases, or secret_ref hold characters outside the safe set")
	cmd.Flags().IntVar(&limit, "limit", 0,
		"max targets per page (1..500, server default 100 when omitted)")
	cmd.Flags().StringVar(&cursor, "cursor", "",
		"keyset pagination cursor (the last name from the previous page)")
	cmd.Flags().BoolVar(&jsonOut, "json", false,
		"emit machine-readable JSON to stdout instead of the human table")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL to query (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

type listOptions struct {
	Product           string
	UnsafeNames       bool
	Limit             int
	Cursor            string
	JSONOut           bool
	BackplaneOverride string
}

func runList(cmd *cobra.Command, opts listOptions) error {
	// Fail fast on out-of-range --limit. The API clamps internally
	// (FastAPI Query(ge=1, le=500)) but explicit zero/negative would
	// fall through with a 422 surprise. Surface the constraint here.
	if opts.Limit < 0 || opts.Limit > 500 {
		return output.RenderError(
			cmd.ErrOrStderr(),
			output.Unexpected(fmt.Sprintf("--limit must be between 1 and 500; got %d", opts.Limit)),
			opts.JSONOut,
		)
	}
	backplaneURL, err := backplane.Resolve(opts.BackplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), opts.JSONOut)
	}
	statusCode, body, err := getTargets(cmd.Context(), backplaneURL, opts)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, opts.JSONOut)
	}
	if statusCode != http.StatusOK {
		return renderHTTPStatus(cmd, backplaneURL, statusCode, body, opts.JSONOut)
	}
	// #2338 — `GET /api/v1/targets` converged onto the §2 unified list
	// envelope `{"items": [...], "next_cursor": <str|null>}` as its
	// default and only shape (the `?envelope=v2` opt-in that bridged
	// the G0.16-T6 #1312 migration was retired). `getTargets` returns
	// the raw body via the low-level client (preserving the shared
	// 401-retry path); decode the envelope here and render `items`.
	var envelope api.TargetListResponse
	if err := json.Unmarshal(body, &envelope); err != nil {
		return output.RenderError(
			cmd.ErrOrStderr(),
			output.Unexpected(fmt.Sprintf(
				"call %s: decode targets list: %v", backplaneURL, err)),
			opts.JSONOut,
		)
	}
	if opts.JSONOut {
		return output.PrintJSON(cmd.OutOrStdout(), envelope.Items)
	}
	printTargetsTable(cmd.OutOrStdout(), envelope.Items)
	return nil
}

// buildListParams assembles the typed query-parameter struct from the
// per-call options. Exposed for tests so the param wiring stays
// unit-checkable without standing up an httptest.Server. The typed
// client (`oapi-codegen`-generated) handles URL encoding internally,
// so the previous `buildListPath` string-concat helper retired.
func buildListParams(opts listOptions) *api.ListTargetsApiV1TargetsGetParams {
	params := &api.ListTargetsApiV1TargetsGetParams{}
	if opts.Product != "" {
		p := opts.Product
		params.Product = &p
	}
	if opts.UnsafeNames {
		u := true
		params.UnsafeNames = &u
	}
	if opts.Limit > 0 {
		l := opts.Limit
		params.Limit = &l
	}
	if opts.Cursor != "" {
		c := opts.Cursor
		params.Cursor = &c
	}
	return params
}

func getTargets(
	ctx context.Context,
	backplaneURL string,
	opts listOptions,
) (int, []byte, error) {
	// G0.16-T6 Finding A (#1312). Calls the low-level
	// `Client.ListTargetsApiV1TargetsGet` (which returns *http.Response)
	// instead of `*WithResponse` because oapi-codegen's generated
	// parser fails on the envelope=v2 multi-shape 200 response
	// (`struct{union json.RawMessage}` with an unexported discriminator
	// the parser can't bind). Reading the body manually keeps the
	// default bare-list path working until the codegen ships an
	// `.AsXxx()` helper.
	authed, err := newAuthedClient(ctx, backplaneURL)
	if err != nil {
		return 0, nil, err
	}
	params := buildListParams(opts)
	rsp, err := retryHTTPOn401(ctx, authed,
		func(ctx context.Context) (*http.Response, error) {
			return authed.ListTargetsApiV1TargetsGet(ctx, params)
		},
	)
	if err != nil {
		return 0, nil, err
	}
	defer func() { _ = rsp.Body.Close() }()
	body, err := io.ReadAll(rsp.Body)
	if err != nil {
		return rsp.StatusCode, nil, fmt.Errorf("read targets list body: %w", err)
	}
	return rsp.StatusCode, body, nil
}

// printTargetsTable renders the list as a compact, scannable table.
// Columns: NAME, ALIASES, PRODUCT, HOST, CAPTURE per the issue's acceptance
// criterion 1, then HIGH RISK. ID is omitted from the human view (operators rarely
// need the UUID; --json surfaces it).
func printTargetsTable(w io.Writer, summaries []api.TargetSummary) {
	if len(summaries) == 0 {
		fmt.Fprintln(w, "no targets registered in this tenant")
		return
	}
	fmt.Fprintf(w, "%-30s %-30s %-20s %-30s %-8s %s\n", "NAME", "ALIASES", "PRODUCT", "HOST", "CAPTURE", "HIGH RISK")
	for _, s := range summaries {
		aliases := "-"
		if len(s.Aliases) > 0 {
			aliases = strings.Join(s.Aliases, ",")
		}
		capture := "inherit"
		if s.FlightRecorderCapture != nil {
			capture = fmt.Sprintf("%t", *s.FlightRecorderCapture)
		}
		fmt.Fprintf(w, "%-30s %-30s %-20s %-30s %-8s %s\n",
			truncate(s.Name, 30),
			truncate(aliases, 30),
			truncate(s.Product, 20),
			truncate(s.Host, 30),
			capture,
			highRiskText(s.HighRisk, (*string)(s.HighRiskSource)),
		)
	}
}
