// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package kb

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"

	openapi_types "github.com/oapi-codegen/runtime/types"
	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/backplane"
	"github.com/evoila/meho/cli/internal/output"
)

// maxHistoryPage is the largest page the backplane lists.
const maxHistoryPage = 100

// historyOptions holds the flags of history, diff and restore, and of
// `show --revision`.
type historyOptions struct {
	Slug              string
	Revision          string
	Against           string
	ExpectedRevision  string
	Limit             int
	Before            int
	JSONOut           bool
	BackplaneOverride string
}

func addCommonFlags(cmd *cobra.Command, opts *historyOptions) {
	cmd.Flags().BoolVar(&opts.JSONOut, "json", false, "print the raw JSON answer")
	cmd.Flags().StringVar(&opts.BackplaneOverride, "backplane", "",
		"backplane URL to query (defaults to the URL recorded by the most recent `meho login`)")
}

// newHistoryCmd returns `meho kb history <slug>` (role: operator).
func newHistoryCmd() *cobra.Command {
	var opts historyOptions
	cmd := &cobra.Command{
		Use:   "history <slug>",
		Short: "List the revisions of a kb entry, newest first",
		Long: "history calls GET /api/v1/kb/{slug}/revisions and lists one page of " +
			"revisions: number, time, writer, what changed (text, header) and id. When " +
			"there are older ones, the last line says how to list them. Read one with " +
			"`meho kb show <slug> --revision <id>`, compare with `meho kb diff`, and " +
			"bring one back with `meho kb restore`. Only the tenant that owns an entry " +
			"sees its history.",
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			opts.Slug = args[0]
			if cmd.Flags().Changed("before") && opts.Before < 1 {
				return badInput(cmd, fmt.Errorf("--before must be a revision number; got %d", opts.Before), opts.JSONOut)
			}
			return runHistory(cmd, opts)
		},
	}
	cmd.Flags().IntVar(&opts.Limit, "limit", 20, "revisions to list (1..100)")
	cmd.Flags().IntVar(&opts.Before, "before", 0, "list only revisions older than this number")
	addCommonFlags(cmd, &opts)
	return cmd
}

// newDiffCmd returns `meho kb diff <slug> --revision <id>` (role: operator).
func newDiffCmd() *cobra.Command {
	var opts historyOptions
	cmd := &cobra.Command{
		Use:   "diff <slug>",
		Short: "Show what changed between two revisions of a kb entry",
		Long: "diff calls GET /api/v1/kb/{slug}/revisions/{revision}/diff and shows what " +
			"changed from --revision to --against (default: the current revision), in " +
			"the text (line by line) and in the header.",
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			opts.Slug = args[0]
			return runDiff(cmd, opts)
		},
	}
	cmd.Flags().StringVar(&opts.Revision, "revision", "", "revision id to compare from (required)")
	cmd.Flags().StringVar(&opts.Against, "against", "",
		"revision id to compare with (default: the current revision)")
	addCommonFlags(cmd, &opts)
	return cmd
}

// newRestoreCmd returns `meho kb restore <slug> --revision <id>` (role: tenant_admin).
func newRestoreCmd() *cobra.Command {
	var opts historyOptions
	cmd := &cobra.Command{
		Use:   "restore <slug>",
		Short: "Restore an old revision of a kb entry as a new revision",
		Long: "restore calls POST /api/v1/kb/{slug}/restore. The old text and header become " +
			"a new revision; every older revision stays. A revision stored without a " +
			"header restores the text and keeps the current header. When the entry " +
			"changed after --expected-revision, nothing is written. Without that flag " +
			"the entry is read first, and the revision it is at then is used. Needs the " +
			"tenant_admin role.",
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			opts.Slug = args[0]
			return runRestore(cmd, opts)
		},
	}
	cmd.Flags().StringVar(&opts.Revision, "revision", "", "revision id to restore (required)")
	cmd.Flags().StringVar(&opts.ExpectedRevision, "expected-revision", "",
		"current revision id as you read it (default: read it now)")
	addCommonFlags(cmd, &opts)
	return cmd
}

// revisionFlag reads a flag that holds a revision id. An empty value
// gives nil unless the flag is required.
func revisionFlag(name, value string, required bool) (*openapi_types.UUID, error) {
	if value == "" {
		if required {
			return nil, fmt.Errorf("--%s is required: a revision id from `meho kb history <slug>`", name)
		}
		return nil, nil
	}
	var id openapi_types.UUID
	if err := id.UnmarshalText([]byte(value)); err != nil {
		return nil, fmt.Errorf("--%s must be a revision id (a UUID): %w", name, err)
	}
	return &id, nil
}

// badInput renders a problem with the command line, before any request.
func badInput(cmd *cobra.Command, err error, jsonOut bool) error {
	return output.RenderError(cmd.ErrOrStderr(), output.Unexpected(err.Error()), jsonOut)
}

// fetch sends one request, renders every failure and decodes a 200 into
// out. A returned error is already shown and is the command's result.
func fetch(
	cmd *cobra.Command,
	opts historyOptions,
	out any,
	send func(ctx context.Context, client *api.AuthedClient) (*http.Response, error),
) error {
	backplaneURL, err := backplane.Resolve(opts.BackplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), opts.JSONOut)
	}
	authed, err := newAuthedClient(cmd.Context(), backplaneURL)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, opts.JSONOut)
	}
	type answer struct {
		status int
		body   []byte
	}
	resp, err := retryOn401(cmd.Context(), authed,
		func(ctx context.Context) (*answer, error) {
			r, err := send(ctx, authed)
			if err != nil {
				return nil, err
			}
			defer r.Body.Close()
			body, err := io.ReadAll(r.Body)
			if err != nil {
				return nil, err
			}
			return &answer{status: r.StatusCode, body: body}, nil
		},
		func(a *answer) int { return a.status },
	)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, opts.JSONOut)
	}
	if resp.status != http.StatusOK {
		return renderHTTPStatus(cmd, backplaneURL, resp.status, resp.body, opts.JSONOut)
	}
	if err := json.Unmarshal(resp.body, out); err != nil {
		return badInput(cmd, fmt.Errorf("call %s: the answer cannot be read: %w", backplaneURL, err), opts.JSONOut)
	}
	return nil
}

func runHistory(cmd *cobra.Command, opts historyOptions) error {
	if opts.Slug == "" {
		return badInput(cmd, errors.New("history requires a non-empty <slug> argument"), opts.JSONOut)
	}
	if opts.Limit < 1 || opts.Limit > maxHistoryPage {
		return badInput(cmd, fmt.Errorf("--limit must be between 1 and %d; got %d", maxHistoryPage, opts.Limit), opts.JSONOut)
	}
	if opts.Before < 0 {
		return badInput(cmd, fmt.Errorf("--before must be a revision number; got %d", opts.Before), opts.JSONOut)
	}
	params := &api.ListKbRevisionsApiV1KbSlugRevisionsGetParams{Limit: &opts.Limit}
	if opts.Before > 0 {
		params.Before = &opts.Before
	}
	var page api.KbRevisionPage
	if err := fetch(cmd, opts, &page, func(ctx context.Context, c *api.AuthedClient) (*http.Response, error) {
		return c.ListKbRevisionsApiV1KbSlugRevisionsGet(ctx, opts.Slug, params)
	}); err != nil {
		return err
	}
	if opts.JSONOut {
		return output.PrintJSON(cmd.OutOrStdout(), page)
	}
	printHistory(cmd.OutOrStdout(), page)
	return nil
}

func printHistory(w io.Writer, page api.KbRevisionPage) {
	if len(page.Revisions) == 0 {
		fmt.Fprintln(w, "no revisions")
		return
	}
	fmt.Fprintf(w, "%-5s %-20s %-24s %-13s %s\n", "REV", "TIME", "BY", "CHANGED", "ID")
	for _, r := range page.Revisions {
		by := "not known"
		if r.WrittenBy != nil {
			by = *r.WrittenBy
		}
		note := ""
		if page.CurrentRevisionId != nil && *page.CurrentRevisionId == r.RevisionId {
			note = "  (current)"
		}
		if r.RestoredFrom != nil {
			note += "  (restored from " + r.RestoredFrom.String() + ")"
		}
		fmt.Fprintf(w, "%-5d %-20s %-24s %-13s %s%s\n",
			r.RevisionNumber, r.CreatedAt.UTC().Format("2006-01-02T15:04:05Z"),
			output.SafeText(truncate(by, 24)), changedText(r), r.RevisionId, note)
	}
	if page.NextBefore != nil {
		fmt.Fprintf(w, "older revisions: meho kb history %s --before %d\n", output.SafeText(page.Slug), *page.NextBefore)
	}
}

// changedText names what a revision changed. "text, ?" means that it is
// not known whether the header changed too.
func changedText(r api.KbRevisionSummary) string {
	var parts []string
	if r.BodyChanged {
		parts = append(parts, "text")
	}
	if r.MetadataChanged == nil {
		parts = append(parts, "?")
	} else if *r.MetadataChanged {
		parts = append(parts, "header")
	}
	if len(parts) == 0 {
		return "nothing"
	}
	return strings.Join(parts, ", ")
}

func runDiff(cmd *cobra.Command, opts historyOptions) error {
	if opts.Slug == "" {
		return badInput(cmd, errors.New("diff requires a non-empty <slug> argument"), opts.JSONOut)
	}
	from, err := revisionFlag("revision", opts.Revision, true)
	if err != nil {
		return badInput(cmd, err, opts.JSONOut)
	}
	against, err := revisionFlag("against", opts.Against, false)
	if err != nil {
		return badInput(cmd, err, opts.JSONOut)
	}
	params := &api.CompareKbRevisionsApiV1KbSlugRevisionsRevisionIdDiffGetParams{Against: against}
	var diff api.KbRevisionDiff
	if err := fetch(cmd, opts, &diff, func(ctx context.Context, c *api.AuthedClient) (*http.Response, error) {
		return c.CompareKbRevisionsApiV1KbSlugRevisionsRevisionIdDiffGet(ctx, opts.Slug, *from, params)
	}); err != nil {
		return err
	}
	if opts.JSONOut {
		return output.PrintJSON(cmd.OutOrStdout(), diff)
	}
	printDiff(cmd.OutOrStdout(), diff)
	return nil
}

func printDiff(w io.Writer, d api.KbRevisionDiff) {
	switch {
	case d.BodyDiff != "":
		fmt.Fprintln(w, output.SafeLines(d.BodyDiff))
		if d.BodyDiffTruncated {
			fmt.Fprintln(w, "(the list of changes was cut: the texts differ in more lines)")
		}
	case d.BodyChanged:
		fmt.Fprintln(w, "only the line ends of the text differ")
	default:
		fmt.Fprintln(w, "the text is the same")
	}
	if d.MetadataChanges == nil {
		fmt.Fprintln(w, "header changes are not known: one revision was stored without its header")
		return
	}
	for _, c := range *d.MetadataChanges {
		fmt.Fprintf(w, "header %s %s: %s -> %s\n",
			output.SafeText(c.Key), c.Change, headerValue(c.Before), headerValue(c.After))
	}
}

func headerValue(v any) string {
	raw, err := json.Marshal(v)
	if err != nil {
		return "?"
	}
	return output.SafeText(string(raw))
}

func runRestore(cmd *cobra.Command, opts historyOptions) error {
	if opts.Slug == "" {
		return badInput(cmd, errors.New("restore requires a non-empty <slug> argument"), opts.JSONOut)
	}
	old, err := revisionFlag("revision", opts.Revision, true)
	if err != nil {
		return badInput(cmd, err, opts.JSONOut)
	}
	expected, err := revisionFlag("expected-revision", opts.ExpectedRevision, false)
	if err != nil {
		return badInput(cmd, err, opts.JSONOut)
	}
	if expected == nil {
		var now api.KbEntry
		if err := fetch(cmd, opts, &now, func(ctx context.Context, c *api.AuthedClient) (*http.Response, error) {
			return c.ShowKbApiV1KbSlugGet(ctx, opts.Slug, nil)
		}); err != nil {
			return err
		}
		if now.RevisionId == nil {
			return badInput(cmd, fmt.Errorf("kb entry %q has no stored revision", opts.Slug), opts.JSONOut)
		}
		expected = now.RevisionId
	}
	req := api.KbRestoreRequest{RevisionId: *old, ExpectedRevision: *expected}
	var entry api.KbEntry
	if err := fetch(cmd, opts, &entry, func(ctx context.Context, c *api.AuthedClient) (*http.Response, error) {
		return c.RestoreKbRevisionApiV1KbSlugRestorePost(ctx, opts.Slug,
			&api.RestoreKbRevisionApiV1KbSlugRestorePostParams{}, req)
	}); err != nil {
		return err
	}
	if opts.JSONOut {
		return output.PrintJSON(cmd.OutOrStdout(), entry)
	}
	if entry.RevisionId == nil {
		return badInput(cmd, errors.New("the backplane answered without the new revision id"), opts.JSONOut)
	}
	fmt.Fprintf(cmd.OutOrStdout(), "restored kb entry %s from revision %s; the new revision is %s\n",
		output.SafeText(entry.Slug), old, entry.RevisionId)
	return nil
}

// runShowRevision prints one old revision: its text, or with --json the
// whole answer with the header.
func runShowRevision(cmd *cobra.Command, opts historyOptions) error {
	id, err := revisionFlag("revision", opts.Revision, true)
	if err != nil {
		return badInput(cmd, err, opts.JSONOut)
	}
	var revision api.KbEntryRevision
	if err := fetch(cmd, opts, &revision, func(ctx context.Context, c *api.AuthedClient) (*http.Response, error) {
		return c.ShowKbRevisionApiV1KbSlugRevisionsRevisionIdGet(ctx, opts.Slug, *id, nil)
	}); err != nil {
		return err
	}
	if opts.JSONOut {
		return output.PrintJSON(cmd.OutOrStdout(), revision)
	}
	printEntryBody(cmd.OutOrStdout(), &api.KbEntry{Body: revision.Body})
	return nil
}
