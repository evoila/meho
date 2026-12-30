// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package operation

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

// SearchHit mirrors the backend OperationSearchHit Pydantic model.
// summary / description / group_key are nullable per the backend's
// frozen pydantic model — pointer-typed here so the JSON unmarshal
// preserves the null vs. zero-value distinction.
//
// The three score fields are only on the wire when a tenant_admin
// asks for them (--scores, #3668); omitempty keeps them out of the
// --json output when the backend did not send them.
//
// RequiredParams and TargetRequired are call hints on each ranked hit
// (#4331); omitempty and the pointer keep them out of --json output when
// omitted.
//
// Kept hand-written for the same reason as GroupSummary (see
// groups.go): the FastAPI route types its response as
// `dict[str, Any]`, so the oapi-codegen generator emits no
// `OperationSearchHit` model worth using. Promoting the FastAPI
// response to a typed model so the generator picks it up is a
// separate backend Task explicitly out of scope for G0.12-T2 #1260.
type SearchHit struct {
	OpID             string    `json:"op_id"`
	Summary          *string   `json:"summary"`
	Description      *string   `json:"description"`
	GroupKey         *string   `json:"group_key"`
	SafetyLevel      string    `json:"safety_level"`
	RequiresApproval bool      `json:"requires_approval"`
	RequiredParams   *[]string `json:"required_params,omitempty"`
	TargetRequired   *bool     `json:"target_required,omitempty"`
	FusedScore       float64   `json:"fused_score,omitempty"`
	Bm25Score        *float64  `json:"bm25_score,omitempty"`
	CosineScore      *float64  `json:"cosine_score,omitempty"`
}

// SearchResponse is the JSON envelope returned by
// GET /api/v1/operations/search. Hand-typed for the same reason as
// SearchHit above.
//
// OperationsMore is only on the wire when a group listing (--group
// without a query) left operations out because of --limit.
type SearchResponse struct {
	Hits            []SearchHit    `json:"hits"`
	QueryDurationMs float64        `json:"query_duration_ms"`
	OperationsMore  int            `json:"operations_more,omitempty"`
	RawOperations   *RawOperations `json:"raw_operations,omitempty"`
}

// rateLimitedError is returned when the backplane answers the search
// with HTTP 200 and a `status: "rate_limited"` envelope instead of
// hits or a contract. The caller is over its per-minute dispatch
// budget; the envelope says how long to wait.
type rateLimitedError struct {
	Limit             int
	RetryAfterSeconds int
	Message           string
}

func (e *rateLimitedError) Error() string {
	if e.RetryAfterSeconds > 0 {
		return fmt.Sprintf(
			"rate limited: %d requests per minute allowed; wait %d seconds and try again",
			e.Limit, e.RetryAfterSeconds,
		)
	}
	if e.Message != "" {
		return "rate limited: " + e.Message
	}
	return "rate limited: wait a moment and try again"
}

// rateLimitedEnvelope decodes the 200 body far enough to tell a
// rate-limit refusal from a real result. It returns nil for every
// other body, including bodies that are not valid JSON.
func rateLimitedEnvelope(body []byte) *rateLimitedError {
	var env struct {
		Status            string `json:"status"`
		Limit             int    `json:"limit"`
		RetryAfterSeconds int    `json:"retry_after_seconds"`
		Error             string `json:"error"`
	}
	if err := json.Unmarshal(body, &env); err != nil || env.Status != "rate_limited" {
		return nil
	}
	return &rateLimitedError{
		Limit:             env.Limit,
		RetryAfterSeconds: env.RetryAfterSeconds,
		Message:           env.Error,
	}
}

// newSearchCmd returns the `meho operation search` command.
//
// CLI shape:
//
//	meho operation search <connector_id> "<query>" \
//	  [--group <key>]                          # narrow within one group
//	  [--limit N]                              # 1..50, default 10
//	  [--scores]                               # ranking scores (tenant_admin only)
//	  [--include-raw]                          # also show raw operations
//	  [--json]                                 # machine-readable output
//	  [--backplane <url>]                      # override the backplane URL
//
//	meho operation search <connector_id> --group <key>   # list one group
//	meho operation search <connector_id> --op-id <op_id> [--json]
//
// Exit codes mirror groups.
func newSearchCmd() *cobra.Command {
	var (
		groupKey          string
		limit             int
		opID              string
		scores            bool
		includeRaw        bool
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "search <connector_id> [query]",
		Short: "Search a connector's operations, or show one operation's call contract",
		Long: "search calls GET /api/v1/operations/search with the supplied " +
			"query string against the named connector_id. The backplane runs " +
			"hybrid BM25 + cosine retrieval with Reciprocal Rank Fusion and " +
			"returns the top `--limit` hits (default 10, clamped at 50 by " +
			"the API). --group narrows to one group_key within the connector " +
			"(useful when the connector exposes many groups and the query is " +
			"ambiguous across them). With --group and no query, search lists " +
			"the operations of that group in op_id order, up to --limit.\n\n" +
			"With --op-id, search skips ranking and shows one operation's " +
			"call contract: the exact parameter schema `meho operation call` " +
			"checks params against, small examples, whether a --target is " +
			"needed (pass the target's name, not its id), the result shape, " +
			"and retry rules. No query is needed in this mode.\n\n" +
			"--scores adds the ranking scores to each hit. The backplane " +
			"only honours it for a tenant_admin; for anyone else the hits " +
			"come back without scores.",
		Args:          cobra.RangeArgs(1, 2),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			query := ""
			if len(args) == 2 {
				query = args[1]
			}
			return runSearch(cmd, searchOptions{
				ConnectorID:       args[0],
				Query:             query,
				OpID:              opID,
				GroupKey:          groupKey,
				Limit:             limit,
				Scores:            scores,
				IncludeRaw:        includeRaw,
				JSONOut:           jsonOut,
				BackplaneOverride: backplaneOverride,
			})
		},
	}
	cmd.Flags().StringVar(&groupKey, "group", "",
		"narrow the search to one group_key within the connector")
	cmd.Flags().IntVar(&limit, "limit", 10,
		"max hits to return (1..50, clamped by the API at 50)")
	cmd.Flags().StringVar(&opID, "op-id", "",
		"show this one operation's call contract instead of ranked hits")
	cmd.Flags().BoolVar(&scores, "scores", false,
		"add ranking scores to each hit (honoured for tenant_admin only)")
	cmd.Flags().BoolVar(&includeRaw, "include-raw", false,
		"also show raw operations made from the vendor API description")
	cmd.Flags().BoolVar(&jsonOut, "json", false,
		"emit machine-readable JSON to stdout instead of the human table")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL to query (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

// maxSearchLimit is the most hits one answer holds; the API clamps --limit to it.
const maxSearchLimit = 50

type searchOptions struct {
	ConnectorID       string
	Query             string
	OpID              string
	GroupKey          string
	Limit             int
	Scores            bool
	IncludeRaw        bool
	JSONOut           bool
	BackplaneOverride string
}

func runSearch(cmd *cobra.Command, opts searchOptions) error {
	// A blank query or --group counts as not given, as on the backplane.
	opts.Query = strings.TrimSpace(opts.Query)
	opts.GroupKey = strings.TrimSpace(opts.GroupKey)
	if opts.OpID == "" && opts.Query == "" && opts.GroupKey == "" {
		return output.RenderError(
			cmd.ErrOrStderr(),
			output.Unexpected("a query is required unless --group or --op-id is set"),
			opts.JSONOut,
		)
	}
	// Fail fast on out-of-range --limit. The API clamps at 50 on the
	// upper bound (so passing 100 silently lands 50; documented), but
	// negative / zero values would fall through to the API default and
	// surprise operators who explicitly asked for "no results please".
	if opts.Limit < 1 {
		return output.RenderError(
			cmd.ErrOrStderr(),
			output.Unexpected(fmt.Sprintf("--limit must be >= 1; got %d", opts.Limit)),
			opts.JSONOut,
		)
	}
	backplaneURL, err := backplane.Resolve(opts.BackplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), opts.JSONOut)
	}
	client, err := newAuthedClient(cmd.Context(), backplaneURL)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, opts.JSONOut)
	}
	if opts.OpID != "" {
		return runExactOp(cmd, client, backplaneURL, opts)
	}
	result, err := getSearch(cmd.Context(), client, opts)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, opts.JSONOut)
	}
	if opts.JSONOut {
		return output.PrintJSON(cmd.OutOrStdout(), result)
	}
	if opts.Query == "" {
		printGroupListing(cmd.OutOrStdout(), opts, result)
		return nil
	}
	printSearchTable(cmd.OutOrStdout(), opts.ConnectorID, opts.Query, result, opts.Scores)
	return nil
}

// getSearch issues the typed GET via the generated client. The
// generated GetSearchApiV1OperationsSearchGetParams carries typed
// pointer fields for the optional query params (Q, Group, Limit) — the
// generator emits them as *string / *int so a nil value omits the
// param from the URL. ConnectorId is required and stays a plain
// string; the free-text query is sent via the canonical `q` param
// (#1854; the legacy `query` alias is deprecated). `q` is left out when
// there is no query: then the backplane lists the group.
func getSearch(ctx context.Context, client operationsAPI, opts searchOptions) (*SearchResponse, error) {
	params := &api.GetSearchApiV1OperationsSearchGetParams{
		ConnectorId: opts.ConnectorID,
	}
	if opts.Query != "" {
		params.Q = &opts.Query
	}
	if opts.GroupKey != "" {
		gk := opts.GroupKey
		params.Group = &gk
	}
	if opts.Limit > 0 {
		l := opts.Limit
		params.Limit = &l
	}
	if opts.Scores {
		scores := true
		params.IncludeScores = &scores
	}
	if opts.IncludeRaw {
		includeRaw := true
		params.IncludeRaw = &includeRaw
	}
	body, err := fetchSearch(ctx, client, params)
	if err != nil {
		return nil, err
	}
	var out SearchResponse
	if err := json.Unmarshal(body, &out); err != nil {
		return nil, fmt.Errorf("decode search response: %w", err)
	}
	return &out, nil
}

// fetchSearch sends the search GET (with one token refresh on 401) and
// returns the raw 200 body. Shared by ranked and exact-op mode. A 200
// that carries the backplane's rate_limited envelope is an error, not
// a body: decoding it as hits or a contract would print empty fields
// and exit 0.
func fetchSearch(
	ctx context.Context,
	client operationsAPI,
	params *api.GetSearchApiV1OperationsSearchGetParams,
) ([]byte, error) {
	resp, err := client.GetSearchApiV1OperationsSearchGetWithResponse(ctx, params)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode() == http.StatusUnauthorized {
		if rerr := client.Refresh(ctx); rerr != nil {
			return nil, rerr
		}
		resp, err = client.GetSearchApiV1OperationsSearchGetWithResponse(ctx, params)
		if err != nil {
			return nil, err
		}
	}
	if resp.StatusCode() != http.StatusOK {
		return nil, classifyNon2xx(resp.HTTPResponse, resp.Body)
	}
	if limited := rateLimitedEnvelope(resp.Body); limited != nil {
		return nil, limited
	}
	return resp.Body, nil
}

// printSearchTable renders ranked hits. The score column shows only
// when --scores was asked for; the backend sends scores only to a
// tenant_admin, so for anyone else the column reads "-".
func printSearchTable(w io.Writer, connectorID, query string, r *SearchResponse, scores bool) {
	fmt.Fprintf(w, "search %s %q — %d hit(s) in %.0fms\n",
		connectorID, query, len(r.Hits), r.QueryDurationMs)
	defer printRawNote(w, r.RawOperations)
	if len(r.Hits) == 0 {
		return
	}
	if !scores {
		printHitRows(w, r.Hits)
		return
	}
	fmt.Fprintf(w, "%-40s %6s  %s\n", "op_id", "score", "summary")
	for _, h := range r.Hits {
		score := "     -"
		if h.FusedScore != 0 {
			score = fmt.Sprintf("%6.3f", h.FusedScore)
		}
		fmt.Fprintf(w, "%-40s %s  %s\n",
			truncate(output.SafeText(h.OpID), 40),
			score,
			truncate(output.SafeText(strDeref(h.Summary)), 80),
		)
	}
}

// printGroupListing renders the operations of one group. It says how
// many were left out, so a cut list never reads as the whole group.
func printGroupListing(w io.Writer, opts searchOptions, r *SearchResponse) {
	fmt.Fprintf(w, "group %s %q — %d operation(s) in %.0fms\n",
		opts.ConnectorID, opts.GroupKey, len(r.Hits), r.QueryDurationMs)
	if len(r.Hits) > 0 {
		printHitRows(w, r.Hits)
	}
	if r.OperationsMore > 0 {
		hint := "add a query"
		if opts.Limit < maxSearchLimit {
			hint = fmt.Sprintf("raise --limit (at most %d) or add a query", maxSearchLimit)
		}
		fmt.Fprintf(w, "%d more not shown: %s\n", r.OperationsMore, hint)
	}
	printRawNote(w, r.RawOperations)
}

func printHitRows(w io.Writer, hits []SearchHit) {
	fmt.Fprintf(w, "%-40s %-11s  %s\n", "op_id", "safety", "summary")
	for _, h := range hits {
		fmt.Fprintf(w, "%-40s %-11s  %s\n",
			truncate(output.SafeText(h.OpID), 40),
			output.SafeText(h.SafetyLevel),
			truncate(output.SafeText(strDeref(h.Summary)), 80),
		)
	}
}

// strDeref returns *s or empty string when s is nil. The backend's
// frozen pydantic SearchHit declares summary / description /
// group_key as Optional[str]; a typed connector with no summary on
// a registered op surfaces as JSON null, which lands as nil here.
func strDeref(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}
