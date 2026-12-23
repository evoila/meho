// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package harbor

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"
	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/backplane"
	"github.com/evoila/meho/cli/internal/dispatch"
	"github.com/evoila/meho/cli/internal/output"
)

const (
	artifactResultQueryPageSize = 50
	artifactResultQueryMaxPages = 50
	artifactResultQueryBodyCap  = 4 << 20 // 4 MiB per page
)

// newArtifactCmd returns `meho harbor artifact` with list / info subcommands.
func newArtifactCmd() *cobra.Command {
	cmd := &cobra.Command{
		Use:          "artifact",
		Short:        "List or inspect Harbor artifacts within a repository",
		SilenceUsage: true,
	}
	cmd.AddCommand(newArtifactListCmd())
	cmd.AddCommand(newArtifactInfoCmd())
	return cmd
}

func newArtifactListCmd() *cobra.Command {
	var (
		targetName        string
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "list <project_name> <repository_name>",
		Short: "List artifacts (tags + digests) in a Harbor repository",
		Long: "list dispatches harbor.artifact.list against connector_id=\"harbor-rest-2.x\"\n" +
			"and renders a one-line-per-artifact table of tags, digests, sizes, and push times.\n" +
			"When the backplane reduces a large result into a result handle, list pages the\n" +
			"stored rows automatically so the table still renders.\n" +
			"--json emits the full OperationResult envelope.",
		Example: "  meho harbor artifact list library ubuntu --target prod-harbor\n" +
			"  meho harbor artifact list myproject myimage --target prod-harbor --json",
		Args:          cobra.ExactArgs(2),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runArtifactList(cmd, args[0], args[1], targetName, jsonOut, backplaneOverride)
		},
	}
	cmd.Flags().StringVar(&targetName, "target", "", "Harbor target slug")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "emit the full OperationResult envelope as JSON")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

func runArtifactList(cmd *cobra.Command, projectName, repoName, targetName string, jsonOut bool, backplaneOverride string) error {
	backplaneURL, err := backplane.Resolve(backplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), jsonOut)
	}
	opID := "harbor.artifact.list"
	params := map[string]any{
		"project_name":    projectName,
		"repository_name": repoName,
	}
	r, err := conn.Call(cmd.Context(), backplaneURL, opID, targetName, params)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, jsonOut)
	}
	if jsonOut || r.Status != "ok" {
		return conn.Render(cmd, opID, r, jsonOut, printArtifactList)
	}
	if len(r.Result) > 0 && string(r.Result) != "null" {
		if items, decErr := decodeHarborList(r.Result); decErr == nil {
			return conn.Render(cmd, opID, r, false, func(w io.Writer, res *CallResult) {
				printArtifactTable(w, res, items, nil)
			})
		}
	}
	h, hasHandle := parseArtifactHandle(r.Handle)
	if hasHandle && h.canQuery() {
		handleUUID, uerr := uuid.Parse(h.HandleID)
		if uerr != nil {
			return output.RenderError(cmd.ErrOrStderr(),
				output.Unexpected(fmt.Sprintf("invalid result handle id %q: %v", h.HandleID, uerr)),
				false)
		}
		fetched, ferr := fetchHandleArtifacts(cmd.Context(), backplaneURL, openapi_types.UUID(handleUUID), h.TotalRows)
		if ferr != nil {
			var apiErr *dispatch.APIResponseError
			if errors.As(ferr, &apiErr) && apiErr.StatusCode == http.StatusForbidden {
				if len(h.SampleRows) > 0 {
					inc := &artifactIncomplete{
						Shown:  len(h.SampleRows),
						Total:  h.totalRows(len(h.SampleRows)),
						Reason: "result-query returned HTTP 403; Operator role is required to read stored result handles",
					}
					return conn.Render(cmd, opID, r, false, func(w io.Writer, res *CallResult) {
						printArtifactTable(w, res, h.SampleRows, inc)
					})
				}
				return output.RenderError(cmd.ErrOrStderr(),
					output.InsufficientRole(fmt.Sprintf("read stored artifact list (%s): HTTP 403: %s", h.HandleID, apiErr.Body)).WithRefusal(apiErr.StatusCode, apiErr.Body),
					false)
			}
			return renderArtifactFetchError(cmd, backplaneURL, ferr)
		}
		renderResult := r
		if fetched.Incomplete == nil && !isIncompleteDelivery(r.Delivery) {
			copied := *r
			copied.Handle = nil
			renderResult = &copied
		}
		return conn.Render(cmd, opID, renderResult, false, func(w io.Writer, res *CallResult) {
			printArtifactTable(w, res, fetched.Items, fetched.Incomplete)
		})
	}
	if hasHandle && !h.canQuery() && len(h.SampleRows) > 0 {
		inc := &artifactIncomplete{
			Shown:  len(h.SampleRows),
			Total:  h.totalRows(len(h.SampleRows)),
			Reason: "full result handle unavailable",
		}
		return conn.Render(cmd, opID, r, false, func(w io.Writer, res *CallResult) {
			printArtifactTable(w, res, h.SampleRows, inc)
		})
	}
	return conn.Render(cmd, opID, r, false, printArtifactList)
}

func isIncompleteDelivery(delivery *string) bool {
	return delivery != nil && (*delivery == "partial" || *delivery == "unavailable")
}

type artifactHandle struct {
	HandleID   string           `json:"handle_id"`
	TotalRows  *int             `json:"total_rows"`
	SampleRows []map[string]any `json:"sample_rows"`
	FetchMore  *struct {
		DrillIn *struct {
			Available *bool   `json:"available"`
			Reason    *string `json:"reason"`
		} `json:"drill_in"`
	} `json:"fetch_more"`
}

func (h artifactHandle) canQuery() bool {
	if h.HandleID == "" {
		return false
	}
	if h.FetchMore != nil {
		return h.FetchMore.DrillIn != nil &&
			h.FetchMore.DrillIn.Available != nil &&
			*h.FetchMore.DrillIn.Available
	}
	return true
}

func (h artifactHandle) totalRows(fallback int) int {
	if h.TotalRows != nil && *h.TotalRows >= fallback {
		return *h.TotalRows
	}
	return fallback
}

func parseArtifactHandle(raw json.RawMessage) (artifactHandle, bool) {
	if len(raw) == 0 || string(raw) == "null" {
		return artifactHandle{}, false
	}
	var h artifactHandle
	if err := json.Unmarshal(raw, &h); err != nil {
		return artifactHandle{}, false
	}
	if h.HandleID == "" && len(h.SampleRows) == 0 {
		return artifactHandle{}, false
	}
	return h, true
}

type artifactIncomplete struct {
	Shown      int
	Total      int
	StoredRows int
	Reason     string
}

type fetchedArtifacts struct {
	Items      []map[string]any
	Incomplete *artifactIncomplete
}

type artifactContractError struct {
	msg string
}

func (e *artifactContractError) Error() string { return e.msg }

func renderArtifactFetchError(cmd *cobra.Command, backplaneURL string, err error) error {
	var contractErr *artifactContractError
	var maxBytesErr *http.MaxBytesError
	if errors.As(err, &contractErr) || errors.As(err, &maxBytesErr) {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected(fmt.Sprintf("call %s: %v", backplaneURL, err)),
			false)
	}
	return renderRequestError(cmd, backplaneURL, err, false)
}

type resultQueryPage struct {
	Rows         *[]json.RawMessage `json:"rows"`
	Offset       int                `json:"offset"`
	Limit        int                `json:"limit"`
	ReturnedRows int                `json:"returned_rows"`
	TotalRows    *int               `json:"total_rows"`
	StoredRows   *int               `json:"stored_rows"`
	Truncated    bool               `json:"truncated"`
}

func fetchHandleArtifacts(
	ctx context.Context,
	backplaneURL string,
	handleID openapi_types.UUID,
	handleTotalRows *int,
) (*fetchedArtifacts, error) {
	client, err := api.NewAuthedClient(ctx, backplaneURL, api.AuthedClientOptions{
		ResponseBodyLimit: artifactResultQueryBodyCap,
	})
	if err != nil {
		return nil, err
	}
	offset := 0
	limit := artifactResultQueryPageSize
	var (
		items      []map[string]any
		totalRows  int
		storedRows int
		truncated  bool
	)
	hitPageCap := false
	for pages := 0; ; {
		if pages >= artifactResultQueryMaxPages {
			hitPageCap = true
			break
		}
		page, retrySmaller, err := fetchArtifactResultPage(ctx, client, handleID, offset, limit)
		if retrySmaller && limit > 1 {
			limit /= 2
			continue
		}
		if err != nil {
			return nil, err
		}
		pages++
		rows := *page.Rows
		totalRows = *page.TotalRows
		storedRows = *page.StoredRows
		if page.Truncated {
			truncated = true
		}
		for i, raw := range rows {
			var row map[string]any
			if err := json.Unmarshal(raw, &row); err != nil || row == nil {
				return nil, &artifactContractError{
					msg: fmt.Sprintf("decode artifact row %d from handle %s: expected JSON object", offset+i, handleID),
				}
			}
			items = append(items, row)
		}
		if len(rows) == 0 {
			break
		}
		offset += len(rows)
		if storedRows > 0 && len(items) >= storedRows {
			break
		}
		if storedRows == 0 && len(items) >= totalRows {
			break
		}
	}
	expectedTotal := totalRows
	if handleTotalRows != nil && *handleTotalRows > expectedTotal {
		expectedTotal = *handleTotalRows
	}
	var inc *artifactIncomplete
	if truncated || hitPageCap || expectedTotal > len(items) || storedRows > len(items) {
		total := expectedTotal
		if storedRows > total {
			total = storedRows
		}
		if len(items) > total {
			total = len(items)
		}
		reason := ""
		if hitPageCap {
			reason = fmt.Sprintf("stopped after %d pages", artifactResultQueryMaxPages)
		} else if truncated && storedRows > 0 && storedRows < total {
			reason = fmt.Sprintf("stored rows capped at %d", storedRows)
		}
		inc = &artifactIncomplete{
			Shown:      len(items),
			Total:      total,
			StoredRows: storedRows,
			Reason:     reason,
		}
	}
	return &fetchedArtifacts{Items: items, Incomplete: inc}, nil
}

func fetchArtifactResultPage(
	ctx context.Context,
	client *api.AuthedClient,
	handleID openapi_types.UUID,
	offset int,
	limit int,
) (*resultQueryPage, bool, error) {
	body := api.ResultQueryBody{
		HandleId: handleID,
		Offset:   &offset,
		Limit:    &limit,
	}
	apiParams := &api.PostResultQueryApiV1OperationsResultQueryPostParams{}
	resp, err := client.PostResultQueryApiV1OperationsResultQueryPost(ctx, apiParams, body)
	if err != nil {
		return nil, false, err
	}
	if resp.StatusCode == http.StatusUnauthorized {
		_, _ = io.Copy(io.Discard, resp.Body)
		_ = resp.Body.Close()
		if rerr := client.Refresh(ctx); rerr != nil {
			return nil, false, rerr
		}
		resp, err = client.PostResultQueryApiV1OperationsResultQueryPost(ctx, apiParams, body)
		if err != nil {
			return nil, false, err
		}
	}
	raw, readErr := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if readErr != nil {
		return nil, false, readErr
	}
	if resp.StatusCode != http.StatusOK {
		if isOutputTooLarge422(resp.StatusCode, raw) {
			return nil, true, &dispatch.APIResponseError{
				StatusCode: resp.StatusCode,
				Body:       strings.TrimSpace(string(raw)),
			}
		}
		return nil, false, &dispatch.APIResponseError{
			StatusCode: resp.StatusCode,
			Body:       strings.TrimSpace(string(raw)),
		}
	}
	var page resultQueryPage
	if err := json.Unmarshal(raw, &page); err != nil {
		return nil, false, &artifactContractError{
			msg: fmt.Sprintf("decode result-query response: %v", err),
		}
	}
	if page.Rows == nil || page.TotalRows == nil || page.StoredRows == nil {
		return nil, false, &artifactContractError{
			msg: "decode result-query response: missing required fields (rows, total_rows, stored_rows)",
		}
	}
	if *page.TotalRows < 0 || *page.StoredRows < 0 {
		return nil, false, &artifactContractError{
			msg: fmt.Sprintf("decode result-query response: invalid negative row count (total_rows=%d, stored_rows=%d)", *page.TotalRows, *page.StoredRows),
		}
	}
	return &page, false, nil
}

func isOutputTooLarge422(statusCode int, body []byte) bool {
	if statusCode != http.StatusUnprocessableEntity {
		return false
	}
	var env struct {
		Detail struct {
			Reason string `json:"reason"`
		} `json:"detail"`
	}
	if err := json.Unmarshal(body, &env); err != nil {
		return false
	}
	return env.Detail.Reason == "output_too_large"
}

func printArtifactList(w io.Writer, r *CallResult) {
	if r.Status != "ok" {
		fmt.Fprintf(w, "%s harbor.artifact.list — status=%s (%.0fms)\n", ConnectorID, r.Status, r.DurationMs)
		printErrorTrailer(w, r)
		return
	}
	if (len(r.Result) == 0 || string(r.Result) == "null") && isIncompleteDelivery(r.Delivery) {
		fmt.Fprintf(w, "%s harbor.artifact.list — status=%s (%.0fms)\n", ConnectorID, r.Status, r.DurationMs)
		fmt.Fprintf(w, "  result unavailable: delivery was %s\n", output.SafeText(*r.Delivery))
		return
	}
	items, err := decodeHarborList(r.Result)
	if err != nil {
		fmt.Fprintf(w, "%s harbor.artifact.list — status=%s (%.0fms)\n", ConnectorID, r.Status, r.DurationMs)
		fallbackResultRender(w, r)
		return
	}
	printArtifactTable(w, r, items, nil)
}

func printArtifactTable(w io.Writer, r *CallResult, items []map[string]any, inc *artifactIncomplete) {
	fmt.Fprintf(w, "%s harbor.artifact.list — status=%s (%.0fms)\n", ConnectorID, r.Status, r.DurationMs)
	if len(items) == 0 && inc == nil {
		if isIncompleteDelivery(r.Delivery) {
			fmt.Fprintf(w, "  result unavailable: delivery was %s\n", output.SafeText(*r.Delivery))
			return
		}
		fmt.Fprintf(w, "  (0 artifacts)\n")
		return
	}
	if len(items) > 0 {
		fmt.Fprintf(w, "%-28s %-20s %10s  %s\n", "tags", "digest", "size", "pushed")
		for _, artifact := range items {
			tagsCell := formatArtifactTags(artifact["tags"])
			digestCell := formatArtifactDigest(artifact["digest"])
			sizeCell := formatArtifactSize(artifact["size"])
			pushedCell := formatArtifactPushTime(artifact["push_time"])
			fmt.Fprintf(w, "%-28s %-20s %10s  %s\n",
				truncate(tagsCell, 28),
				truncate(digestCell, 20),
				sizeCell,
				pushedCell,
			)
		}
	}
	if inc != nil {
		if inc.Reason != "" {
			fmt.Fprintf(w, "  showing %d of %d artifacts (incomplete; %s)\n", inc.Shown, inc.Total, inc.Reason)
		} else {
			fmt.Fprintf(w, "  showing %d of %d artifacts (incomplete)\n", inc.Shown, inc.Total)
		}
	}
}

func formatArtifactTags(raw any) string {
	tags, _ := raw.([]any)
	names := make([]string, 0, len(tags))
	for _, tagAny := range tags {
		tagMap, _ := tagAny.(map[string]any)
		if tagMap == nil {
			continue
		}
		name, _ := tagMap["name"].(string)
		name = strings.TrimSpace(output.SafeText(name))
		if name != "" {
			names = append(names, name)
		}
	}
	if len(names) == 0 {
		return "<untagged>"
	}
	return strings.Join(names, ", ")
}

func formatArtifactDigest(raw any) string {
	digest, _ := raw.(string)
	digest = strings.TrimSpace(output.SafeText(digest))
	if digest == "" {
		return "-"
	}
	return digest
}

func formatArtifactSize(raw any) string {
	var bytes int64
	switch v := raw.(type) {
	case float64:
		if v < 0 {
			return "-"
		}
		bytes = int64(v)
	case int64:
		if v < 0 {
			return "-"
		}
		bytes = v
	case int:
		if v < 0 {
			return "-"
		}
		bytes = int64(v)
	case json.Number:
		n, err := v.Int64()
		if err != nil || n < 0 {
			return "-"
		}
		bytes = n
	default:
		return "-"
	}
	const (
		kib = 1024
		mib = 1024 * kib
		gib = 1024 * mib
	)
	switch {
	case bytes < kib:
		return fmt.Sprintf("%d B", bytes)
	case bytes < mib:
		return fmt.Sprintf("%.1f KiB", float64(bytes)/float64(kib))
	case bytes < gib:
		return fmt.Sprintf("%.1f MiB", float64(bytes)/float64(mib))
	default:
		return fmt.Sprintf("%.1f GiB", float64(bytes)/float64(gib))
	}
}

func formatArtifactPushTime(raw any) string {
	pushTime, _ := raw.(string)
	pushTime = strings.TrimSpace(output.SafeText(pushTime))
	if pushTime == "" {
		return "-"
	}
	if t, err := time.Parse(time.RFC3339Nano, pushTime); err == nil {
		return t.UTC().Format("2006-01-02T15:04:05Z")
	}
	return truncate(pushTime, 24)
}

func newArtifactInfoCmd() *cobra.Command {
	var (
		targetName        string
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "info <project_name> <repository_name> <reference>",
		Short: "Show full metadata for a Harbor artifact by tag or digest",
		Long: "info dispatches harbor.artifact.list/{reference} against\n" +
			"connector_id=\"harbor-rest-2.x\" and renders full artifact metadata\n" +
			"including tags, digest, accessories (SBOM, signature), and scan overview.\n" +
			"<reference> is a tag name or digest (sha256:...).\n" +
			"--json emits the full OperationResult envelope.",
		Example: "  meho harbor artifact info library ubuntu latest --target prod-harbor\n" +
			"  meho harbor artifact info myproject myimage sha256:abc123 --target prod-harbor --json",
		Args:          cobra.ExactArgs(3),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runArtifactInfo(cmd, args[0], args[1], args[2], targetName, jsonOut, backplaneOverride)
		},
	}
	cmd.Flags().StringVar(&targetName, "target", "", "Harbor target slug")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "emit the full OperationResult envelope as JSON")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

func runArtifactInfo(cmd *cobra.Command, projectName, repoName, reference, targetName string, jsonOut bool, backplaneOverride string) error {
	backplaneURL, err := backplane.Resolve(backplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), jsonOut)
	}
	opID := "harbor.artifact.info"
	params := map[string]any{
		"project_name":    projectName,
		"repository_name": repoName,
		"reference":       reference,
	}
	r, err := conn.Call(cmd.Context(), backplaneURL, opID, targetName, params)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, jsonOut)
	}
	return conn.Render(cmd, opID, r, jsonOut, printArtifactInfo)
}

func printArtifactInfo(w io.Writer, r *CallResult) {
	fmt.Fprintf(w, "%s harbor.artifact.info — status=%s (%.0fms)\n",
		ConnectorID, r.Status, r.DurationMs)
	if r.Status != "ok" {
		printErrorTrailer(w, r)
		return
	}
	if len(r.Result) == 0 || string(r.Result) == "null" {
		return
	}
	var artifact struct {
		Digest    string `json:"digest"`
		Size      int64  `json:"size"`
		PushTime  string `json:"push_time"`
		MediaType string `json:"media_type"`
		Tags      []struct {
			Name     string `json:"name"`
			PushTime string `json:"push_time"`
		} `json:"tags"`
		Accessories []struct {
			Type string `json:"type"`
		} `json:"accessories"`
	}
	if err := jsonUnmarshalStrict(r.Result, &artifact); err != nil || artifact.Digest == "" {
		fallbackResultRender(w, r)
		return
	}
	fmt.Fprintf(w, "  digest:     %s\n", artifact.Digest)
	fmt.Fprintf(w, "  size:       %d bytes\n", artifact.Size)
	if artifact.PushTime != "" {
		fmt.Fprintf(w, "  pushed:     %s\n", artifact.PushTime)
	}
	if artifact.MediaType != "" {
		fmt.Fprintf(w, "  media_type: %s\n", artifact.MediaType)
	}
	if len(artifact.Tags) > 0 {
		for _, t := range artifact.Tags {
			fmt.Fprintf(w, "  tag:        %s\n", t.Name)
		}
	}
	for _, acc := range artifact.Accessories {
		fmt.Fprintf(w, "  accessory:  %s\n", acc.Type)
	}
}
