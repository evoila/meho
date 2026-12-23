// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package kb

import (
	"context"
	"fmt"
	"io"
	"net/http"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"
	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/backplane"
	"github.com/evoila/meho/cli/internal/output"
)

// newAddCmd returns the `meho kb add` command.
//
// CLI shape (per issue #418):
//
//	meho kb add <slug> \
//	  --body @file.md|@-|<inline-text> \
//	  [--metadata key=value,key=value] \
//	  [--expected-revision <revision-id>] \
//	  [--create-anyway] [--dry-run] \
//	  [--json] \
//	  [--backplane <url>]
//
// Role: tenant_admin. Operator-role JWT lands as 403
// insufficient_role.
//
// `--body @<path>` reads the named file; `--body @-` reads from
// stdin; bare `--body "text"` accepts inline content. Trailing
// newlines from file / stdin reads are stripped (a 1-line file
// passed via @ doesn't carry a gratuitous final newline through
// the JSON body); embedded newlines are preserved.
//
// `--metadata "k1=v1,k2=v2"` parses to a flat string-keyed map.
// Comma + equals are not escapable in v0.2 — operators who need
// commas / equals inside values should construct the JSON body via
// the REST surface or wait for v0.2.next.
//
// A write without --expected-revision only creates. When the slug
// exists, the backplane refuses it (409 stale_revision) and the error
// shows the current revision and what changed. To update an entry, read
// it (`meho kb show <slug> --json`) and pass its revision_id here.
//
// A new slug is first checked for similar entries. When some exist,
// nothing is written (HTTP 409): the command lists them and exits 1.
// --create-anyway writes the entry anyway; --dry-run writes nothing
// and lists the similar entries (exit 0).
//
// Exit codes:
//   - 0   entry created (201) or updated (200), or a dry run
//   - 1   similar_entries: nothing written, similar entries listed
//   - 2   auth_expired
//   - 3   unreachable
//   - 4   unexpected_response (incl. 422 invalid_slug / missing body)
//   - 5   insufficient_role
func newAddCmd() *cobra.Command {
	var (
		body              string
		metadata          string
		tags              []string
		expectedRevision  string
		jsonOut           bool
		createAnyway      bool
		dryRun            bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "add <slug>",
		Short: "Create or update one kb entry (tenant_admin)",
		Long: "add calls POST /api/v1/kb to create or update one " +
			"kb entry under the operator's tenant. Tenant_admin only — " +
			"operator-role JWT lands as 403 insufficient_role.\n\n" +
			"--body accepts inline text, @<path> to read a file, or " +
			"@- to read from stdin. Trailing newlines from file / " +
			"stdin reads are stripped (a 1-line file passed via @ " +
			"doesn't carry a gratuitous final newline through the " +
			"JSON body); embedded newlines are preserved.\n\n" +
			"--metadata accepts a comma-separated list of key=value " +
			"pairs (`--metadata source=runbook,owner=ops`). Most values " +
			"are stored as strings; `tags=...` is split on spaces or " +
			"semicolons into a list of strings (`--metadata 'tags=a b c'`). " +
			"You can also pass repeatable `--tag` flags (`--tag a --tag b`), " +
			"which land under `metadata.tags` as a list.\n\n" +
			"To update an existing entry, name the revision you read: " +
			"--expected-revision <revision_id> (from `meho kb show <slug> " +
			"--json`). Without it, add only creates; if the slug exists, " +
			"the backplane refuses the write and shows the current " +
			"revision, who changed it and when, and what changed. The " +
			"same refusal applies when the entry changed after the " +
			"revision you named. A change to the metadata alone counts " +
			"as a change.\n\n" +
			"A new slug is first checked for similar entries (same " +
			"product and version, then close in meaning). When some " +
			"exist, nothing is written: the command lists them and exits " +
			"1. Update one of them (`meho kb add <their-slug> " +
			"--expected-revision <revision_id>`), or run " +
			"again with --create-anyway. --dry-run writes nothing and " +
			"lists the similar entries.\n\n" +
			"Exit code 0 means the entry was created (HTTP 201) or " +
			"updated (HTTP 200), or the dry run finished. The summary " +
			"line says which one happened.",
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runAdd(cmd, addOptions{
				Slug:              args[0],
				BodyArg:           body,
				MetadataArg:       metadata,
				TagsArg:           tags,
				ExpectedRevision:  expectedRevision,
				JSONOut:           jsonOut,
				CreateAnyway:      createAnyway,
				DryRun:            dryRun,
				BackplaneOverride: backplaneOverride,
			})
		},
	}
	cmd.Flags().StringVar(&body, "body", "",
		"entry body: inline text, @<path> to read a file, or @- to read from stdin")
	cmd.Flags().StringVar(&metadata, "metadata", "",
		"comma-separated key=value pairs to attach as entry metadata (e.g. owner=ops,source=runbook; tags=... splits on spaces or semicolons into a list)")
	cmd.Flags().StringSliceVar(&tags, "tag", nil,
		"tag to attach under metadata.tags; repeat for multiple tags")
	cmd.Flags().StringVar(&expectedRevision, "expected-revision", "",
		"revision_id of the entry as you read it (required to update an existing slug)")
	cmd.Flags().BoolVar(&createAnyway, "create-anyway", false,
		"create the new entry even when similar entries exist")
	cmd.Flags().BoolVar(&dryRun, "dry-run", false,
		"write nothing; list the similar entries and say whether the write would go through")
	cmd.Flags().BoolVar(&jsonOut, "json", false,
		"emit raw KbEntry JSON instead of the human summary")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL to query (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

type addOptions struct {
	Slug              string
	BodyArg           string
	MetadataArg       string
	TagsArg           []string
	ExpectedRevision  string
	JSONOut           bool
	CreateAnyway      bool
	DryRun            bool
	BackplaneOverride string
}

func runAdd(cmd *cobra.Command, opts addOptions) error {
	if opts.Slug == "" {
		return output.RenderError(
			cmd.ErrOrStderr(),
			output.Unexpected("add requires a non-empty <slug> argument"),
			opts.JSONOut,
		)
	}
	body, err := loadBodyFlag(cmd, opts.BodyArg)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected(err.Error()), opts.JSONOut)
	}
	metadata, err := parseMetadataFlag(opts.MetadataArg)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected(err.Error()), opts.JSONOut)
	}
	metadata = mergeTags(metadata, opts.TagsArg)
	expected, err := parseExpectedRevision(opts.ExpectedRevision)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected(err.Error()), opts.JSONOut)
	}
	backplaneURL, err := backplane.Resolve(opts.BackplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), opts.JSONOut)
	}
	reqBody := buildAddBody(opts.Slug, body, metadata, expected)
	if opts.CreateAnyway {
		reqBody.CreateAnyway = &opts.CreateAnyway
	}
	if opts.DryRun {
		reqBody.DryRun = &opts.DryRun
	}
	resp, err := postAdd(cmd.Context(), backplaneURL, reqBody)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, opts.JSONOut)
	}
	if handled, err := renderSimilarCheck(cmd, backplaneURL, resp, opts); handled {
		return err
	}
	// The backplane answers 201 for a new slug and 200 when it
	// overwrote an existing slug in place (#1845). Both are a
	// successful write; only the summary wording differs.
	var (
		entry *api.KbEntry
		verb  string
	)
	switch resp.StatusCode() {
	case http.StatusCreated:
		entry, verb = resp.JSON201, "created"
	case http.StatusOK:
		entry, verb = decodeJSONBody[api.KbEntry](resp.HTTPResponse, resp.Body), "updated"
	default:
		return renderHTTPStatus(cmd, backplaneURL, resp.StatusCode(), resp.Body, opts.JSONOut)
	}
	// Generated `ParseCreateKbApiV1KbPostResponse` only populates
	// JSON200 / JSON201 when the response has Content-Type containing
	// json AND the matching status (`cli/internal/api/client.gen.go`).
	// A backplane / proxy that returns 200 or 201 with a missing or
	// mistyped content-type leaves the field nil; without this guard
	// the verb would emit `null` in `--json` mode and silently no-op
	// in summary mode (printAddSummary nil-guards). Mirrors the
	// convention in `cli/internal/cmd/status.go:142`.
	if entry == nil {
		return output.RenderError(
			cmd.ErrOrStderr(),
			output.Unexpected(fmt.Sprintf(
				"call %s: HTTP %d without a kb entry payload",
				backplaneURL, resp.StatusCode(),
			)),
			opts.JSONOut,
		)
	}
	if opts.JSONOut {
		return output.PrintJSON(cmd.OutOrStdout(), entry)
	}
	printAddSummary(cmd.OutOrStdout(), entry, verb)
	return nil
}

// buildAddBody assembles the typed POST body. `Metadata` is a
// `*map[string]interface{}` on the generated type: we wire a
// pointer only when the operator supplied --metadata so an unset
// flag stays absent on the wire and the backend's default ({}) is
// applied. The generated `KbEntryCreate` has no `omitempty` JSON
// tag on Metadata; passing a nil pointer is the way to keep the
// field absent.
func buildAddBody(
	slug, body string,
	metadata map[string]any,
	expected *openapi_types.UUID,
) api.KbEntryCreate {
	req := api.KbEntryCreate{Slug: slug, Body: body, ExpectedRevision: expected}
	if metadata != nil {
		// The generated type expects `map[string]interface{}`, which
		// `map[string]any` aliases (Go 1.18+ `any` == `interface{}`).
		// Allocate via the generated alias so future codegen renames
		// surface as a compile error here rather than at the call site.
		md := map[string]interface{}(metadata)
		req.Metadata = &md
	}
	return req
}

func postAdd(
	ctx context.Context,
	backplaneURL string,
	reqBody api.KbEntryCreate,
) (*api.CreateKbApiV1KbPostResponse, error) {
	authed, err := newAuthedClient(ctx, backplaneURL)
	if err != nil {
		return nil, err
	}
	return retryOn401(ctx, authed,
		func(ctx context.Context) (*api.CreateKbApiV1KbPostResponse, error) {
			return authed.CreateKbApiV1KbPostWithResponse(
				ctx,
				&api.CreateKbApiV1KbPostParams{},
				reqBody,
			)
		},
		func(r *api.CreateKbApiV1KbPostResponse) int { return r.StatusCode() },
	)
}

// printAddSummary renders the written entry as a compact one-line
// confirmation plus the round-tripped slug / timestamps. `verb` is
// "created" (201) or "updated" (200) so the operator can tell an
// overwrite from a fresh insert without reading timestamps. Operators
// who want the full body should chase with `meho kb show <slug>`.
// The timestamps come back as `time.Time` from the generated
// `api.KbEntry`; we format with a UTC-ISO8601 shape so the output
// stays operator-readable and matches the pre-migration string
// rendering for the common always-UTC case.
func printAddSummary(w io.Writer, e *api.KbEntry, verb string) {
	if e == nil {
		return
	}
	fmt.Fprintf(w, "%s kb entry %q\n", verb, e.Slug)
	fmt.Fprintf(w, "%-14s %s\n", "id:", e.Id.String())
	fmt.Fprintf(w, "%-14s %s\n", "tenant_id:", e.TenantId.String())
	fmt.Fprintf(w, "%-14s %s\n", "created_at:", e.CreatedAt.UTC().Format("2006-01-02T15:04:05Z"))
	fmt.Fprintf(w, "%-14s %s\n", "updated_at:", e.UpdatedAt.UTC().Format("2006-01-02T15:04:05Z"))
	fmt.Fprintf(w, "%-14s %d bytes\n", "body:", len(e.Body))
}

// parseExpectedRevision reads --expected-revision. An empty value
// means "create only" and gives nil, so the field stays off the wire.
func parseExpectedRevision(value string) (*openapi_types.UUID, error) {
	if value == "" {
		return nil, nil
	}
	id, err := uuid.Parse(value)
	if err != nil {
		return nil, fmt.Errorf("--expected-revision must be a revision id (a UUID): %w", err)
	}
	u := openapi_types.UUID(id)
	return &u, nil
}
