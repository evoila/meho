// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package harbor

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
)

const testArtifactHandleID = "5b2c8f4e-1d3a-4c6b-9e7f-0a1b2c3d4e5f"

func makeArtifactRow(tags []string, digest string, size int64, pushTime string) map[string]any {
	tagObjs := make([]any, 0, len(tags))
	for _, name := range tags {
		tagObjs = append(tagObjs, map[string]any{"name": name})
	}
	return map[string]any{
		"digest":    digest,
		"size":      size,
		"push_time": pushTime,
		"tags":      tagObjs,
	}
}

func runArtifactListCmd(t *testing.T, args ...string) (string, string, error) {
	t.Helper()
	cmd := newArtifactListCmd()
	var stdout, stderr bytes.Buffer
	cmd.SetOut(&stdout)
	cmd.SetErr(&stderr)
	cmd.SetArgs(args)
	err := cmd.Execute()
	return stdout.String(), stderr.String(), err
}

// TestArtifactListUnreducedRendersOneLinePerArtifact — unreduced array
// renders one line per artifact with tags, shortened digest, size, and
// push time, escaping terminal control characters.
func TestArtifactListUnreducedRendersOneLinePerArtifact(t *testing.T) {
	rows := []map[string]any{
		makeArtifactRow(
			[]string{"v0.50.1", "latest"},
			"sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
			52428800,
			"2026-12-15T10:20:30.123Z",
		),
		makeArtifactRow(
			nil,
			"sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210",
			1536,
			"2026-12-14T08:00:00Z",
		),
		makeArtifactRow(
			[]string{"very-long-release-tag-name-for-truncation-check\x1b[31m"},
			"sha256:11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff",
			512,
			"2026-12-13T07:05:00Z",
		),
	}
	rawRows, _ := json.Marshal(rows)

	resultQueryCalled := false
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, CallResult{
				Status:     "ok",
				OpID:       "harbor.artifact.list",
				DurationMs: 42,
				Result:     rawRows,
			})
		},
		"POST /api/v1/operations/result-query": func(w http.ResponseWriter, _ *http.Request) {
			resultQueryCalled = true
			w.WriteHeader(500)
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)

	stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--backplane", srv.URL)
	if err != nil {
		t.Fatalf("execute: %v; stderr=%s", err, stderr)
	}
	if resultQueryCalled {
		t.Fatal("unreduced response must not call result-query")
	}
	if strings.Contains(stdout, "\x1b") {
		t.Fatalf("raw escape sequence leaked into output: %q", stdout)
	}
	// Header line + table header + 3 artifact rows = 5 non-empty lines.
	lines := strings.Split(strings.TrimSpace(stdout), "\n")
	if len(lines) != 5 {
		t.Fatalf("want 5 lines (status + header + 3 artifacts), got %d:\n%s", len(lines), stdout)
	}
	for _, want := range []string{
		"tags", "digest", "size", "pushed",
		"v0.50.1, latest", "sha256:0123456789ab…", "50.0 MiB", "2026-12-15T10:20:30Z",
		"<untagged>", "sha256:fedcba987654…", "1.5 KiB", "2026-12-14T08:00:00Z",
		"512 B",
	} {
		if !strings.Contains(stdout, want) {
			t.Errorf("output missing %q:\n%s", want, stdout)
		}
	}
}

// TestArtifactListReducedFetchesAllRowsFromHandle — the exact #8187
// scenario: 5 artifacts reduced to a summary + handle with 1 sample row.
// The CLI pages result-query and renders all 5 artifacts in the table.
func TestArtifactListReducedFetchesAllRowsFromHandle(t *testing.T) {
	allRows := make([]json.RawMessage, 5)
	for i := range allRows {
		raw, _ := json.Marshal(makeArtifactRow(
			[]string{fmt.Sprintf("v0.50.%d", i)},
			fmt.Sprintf("sha256:%064x", i+1),
			int64((i+1)*1024*1024),
			fmt.Sprintf("2026-12-1%dT10:00:00Z", i),
		))
		allRows[i] = raw
	}

	var queries []struct {
		HandleID string `json:"handle_id"`
		Offset   int    `json:"offset"`
		Limit    int    `json:"limit"`
	}
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, CallResult{
				Status:     "ok",
				OpID:       "harbor.artifact.list",
				DurationMs: 321,
				Result:     json.RawMessage(`{"row_count":5,"sample_bytes":2210,"sample_rows_returned":1,"total":5}`),
				Handle: json.RawMessage(`{"handle_id":"` + testArtifactHandleID + `","total_rows":5,` +
					`"sample_rows":[` + string(allRows[0]) + `],` +
					`"fetch_more":{"drill_in":{"available":true},"native_pagination":{"available":false}}}`),
			})
		},
		"POST /api/v1/operations/result-query": func(w http.ResponseWriter, r *http.Request) {
			var q struct {
				HandleID string `json:"handle_id"`
				Offset   int    `json:"offset"`
				Limit    int    `json:"limit"`
			}
			if err := json.NewDecoder(r.Body).Decode(&q); err != nil {
				t.Errorf("decode result-query: %v", err)
				w.WriteHeader(400)
				return
			}
			queries = append(queries, q)
			// Return 2 rows per page to also exercise multi-page traversal.
			end := q.Offset + 2
			if end > len(allRows) {
				end = len(allRows)
			}
			page := allRows[q.Offset:end]
			writeJSON(t, w, 200, map[string]any{
				"handle_id":     testArtifactHandleID,
				"rows":          page,
				"offset":        q.Offset,
				"limit":         q.Limit,
				"returned_rows": len(page),
				"total_rows":    len(allRows),
				"stored_rows":   len(allRows),
				"truncated":     false,
			})
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)

	stdout, stderr, err := runArtifactListCmd(t, "library", "busybox", "--target", "prod-harbor", "--backplane", srv.URL)
	if err != nil {
		t.Fatalf("execute: %v; stderr=%s", err, stderr)
	}
	if len(queries) != 3 {
		t.Fatalf("expected 3 result-query pages (2+2+1), got %d: %+v", len(queries), queries)
	}
	for i := range allRows {
		wantTag := fmt.Sprintf("v0.50.%d", i)
		if !strings.Contains(stdout, wantTag) {
			t.Errorf("table missing artifact tag %q:\n%s", wantTag, stdout)
		}
	}
	if strings.Contains(stdout, "sample_rows_returned") {
		t.Errorf("must render table, not raw reducer summary JSON:\n%s", stdout)
	}
	if strings.Contains(stdout, "incomplete") {
		t.Errorf("complete 5/5 fetch must not say incomplete:\n%s", stdout)
	}
	if strings.Contains(stdout, "the result above is reduced") {
		t.Errorf("complete 5/5 table must not print reduced-result footer:\n%s", stdout)
	}
}

// TestArtifactListReducedAdaptsToOutputTooLarge422 — when wide rows cause
// HTTP 422 reason=output_too_large, the CLI halves the page size and retries.
func TestArtifactListReducedAdaptsToOutputTooLarge422(t *testing.T) {
	row, _ := json.Marshal(makeArtifactRow([]string{"multiarch"}, "sha256:"+strings.Repeat("a", 64), 104857600, "2026-12-15T00:00:00Z"))
	var limits []int
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, CallResult{
				Status: "ok",
				OpID:   "harbor.artifact.list",
				Result: json.RawMessage(`{"row_count":1,"total":1,"sample_rows_returned":0,"sample_bytes":0}`),
				Handle: json.RawMessage(`{"handle_id":"` + testArtifactHandleID + `","total_rows":1}`),
			})
		},
		"POST /api/v1/operations/result-query": func(w http.ResponseWriter, r *http.Request) {
			var q struct {
				Limit int `json:"limit"`
			}
			_ = json.NewDecoder(r.Body).Decode(&q)
			limits = append(limits, q.Limit)
			if q.Limit > 10 {
				writeJSON(t, w, 422, map[string]any{
					"detail": map[string]any{
						"reason":   "output_too_large",
						"message":  "page exceeds byte budget",
						"delivery": "unavailable",
					},
				})
				return
			}
			writeJSON(t, w, 200, map[string]any{
				"handle_id":     testArtifactHandleID,
				"rows":          []json.RawMessage{row},
				"offset":        0,
				"limit":         q.Limit,
				"returned_rows": 1,
				"total_rows":    1,
				"stored_rows":   1,
				"truncated":     false,
			})
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)

	stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--backplane", srv.URL)
	if err != nil {
		t.Fatalf("execute: %v; stderr=%s", err, stderr)
	}
	if len(limits) < 3 || limits[0] != 50 || limits[1] != 25 || limits[2] != 12 {
		t.Fatalf("expected halving limits [50 25 12 ...], got %v", limits)
	}
	if !strings.Contains(stdout, "multiarch") || !strings.Contains(stdout, "100.0 MiB") {
		t.Fatalf("table missing artifact row after adaptive retry:\n%s", stdout)
	}
}

// TestArtifactListReducedFlagsIncompleteSpill — when stored_rows < total_rows
// (truncated spill), the table explicitly reports incomplete instead of
// pretending the partial list is complete.
func TestArtifactListReducedFlagsIncompleteSpill(t *testing.T) {
	row, _ := json.Marshal(makeArtifactRow([]string{"v1"}, "sha256:"+strings.Repeat("b", 64), 2048, "2026-12-15T00:00:00Z"))
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, CallResult{
				Status: "ok",
				OpID:   "harbor.artifact.list",
				Result: json.RawMessage(`{"row_count":10,"total":10,"sample_rows_returned":1,"sample_bytes":500}`),
				Handle: json.RawMessage(`{"handle_id":"` + testArtifactHandleID + `","total_rows":10}`),
			})
		},
		"POST /api/v1/operations/result-query": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, map[string]any{
				"handle_id":     testArtifactHandleID,
				"rows":          []json.RawMessage{row},
				"offset":        0,
				"limit":         50,
				"returned_rows": 1,
				"total_rows":    10,
				"stored_rows":   1,
				"truncated":     true,
			})
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)

	stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--backplane", srv.URL)
	if err != nil {
		t.Fatalf("execute: %v; stderr=%s", err, stderr)
	}
	if !strings.Contains(stdout, "showing 1 of 10 artifacts (incomplete; stored rows capped at 1)") {
		t.Fatalf("expected incomplete spill notice:\n%s", stdout)
	}
	if !strings.Contains(stdout, "result handle: "+testArtifactHandleID) {
		t.Fatalf("incomplete table should keep result handle footer:\n%s", stdout)
	}
}

// TestArtifactListReducedFailsClosedOnQueryError — 404/500/malformed JSON/
// non-object rows from result-query fail closed instead of printing
// "(0 artifacts)" or a silent fallback.
func TestArtifactListReducedFailsClosedOnQueryError(t *testing.T) {
	cases := []struct {
		name    string
		handler mockHandler
	}{
		{
			name: "http 404 handle not found",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				writeJSON(t, w, 404, map[string]any{"detail": "handle_not_found"})
			},
		},
		{
			name: "http 500 server error",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				writeJSON(t, w, 500, map[string]any{"detail": "internal"})
			},
		},
		{
			name: "malformed json body",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(200)
				_, _ = w.Write([]byte(`{"rows":[`))
			},
		},
		{
			name: "empty json object missing required fields",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(200)
				_, _ = w.Write([]byte(`{}`))
			},
		},
		{
			name: "json null body",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(200)
				_, _ = w.Write([]byte(`null`))
			},
		},
		{
			name: "rows present without total_rows or stored_rows",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(200)
				_, _ = w.Write([]byte(`{"rows":[{"digest":"sha256:1234"}]}`))
			},
		},
		{
			name: "non-object row",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				writeJSON(t, w, 200, map[string]any{
					"handle_id":     testArtifactHandleID,
					"rows":          []any{"not-an-object"},
					"offset":        0,
					"limit":         50,
					"returned_rows": 1,
					"total_rows":    1,
					"stored_rows":   1,
				})
			},
		},
		{
			name: "output_too_large even at limit=1",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				writeJSON(t, w, 422, map[string]any{
					"detail": map[string]any{"reason": "output_too_large"},
				})
			},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			srv := mockBackplane(t, map[string]mockHandler{
				"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
					writeJSON(t, w, 200, CallResult{
						Status: "ok",
						OpID:   "harbor.artifact.list",
						Result: json.RawMessage(`{"row_count":3,"total":3,"sample_rows_returned":1,"sample_bytes":900}`),
						Handle: json.RawMessage(`{"handle_id":"` + testArtifactHandleID + `","total_rows":3}`),
					})
				},
				"POST /api/v1/operations/result-query": tc.handler,
			})
			defer srv.Close()
			primeToken(t, srv.URL)

			stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--backplane", srv.URL)
			if err == nil {
				t.Fatalf("expected fail-closed error; stdout=%q stderr=%q", stdout, stderr)
			}
			if strings.Contains(stdout, "(0 artifacts)") {
				t.Fatalf("failure must never print (0 artifacts): %q", stdout)
			}
		})
	}
}

// TestArtifactListReducedInvalidHandleUUIDFailsClosed — a non-UUID
// handle_id fails closed instead of printing (0 artifacts).
func TestArtifactListReducedInvalidHandleUUIDFailsClosed(t *testing.T) {
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, CallResult{
				Status: "ok",
				OpID:   "harbor.artifact.list",
				Result: json.RawMessage(`{"row_count":2,"total":2}`),
				Handle: json.RawMessage(`{"handle_id":"not-a-uuid","total_rows":2}`),
			})
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)

	stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--backplane", srv.URL)
	if err == nil {
		t.Fatalf("expected error for non-UUID handle_id; stdout=%q stderr=%q", stdout, stderr)
	}
	if !strings.Contains(stderr, "invalid result handle id") {
		t.Errorf("stderr missing invalid handle hint: %q", stderr)
	}
}

// TestArtifactListUnavailableHandleRendersSampleWithIncompleteNotice —
// when fetch_more.drill_in.available is false, do not call result-query;
// render sample_rows with an explicit incomplete warning.
func TestArtifactListUnavailableHandleRendersSampleWithIncompleteNotice(t *testing.T) {
	sample, _ := json.Marshal(makeArtifactRow([]string{"v1.0"}, "sha256:"+strings.Repeat("c", 64), 4096, "2026-12-15T00:00:00Z"))
	queried := false
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, CallResult{
				Status: "ok",
				OpID:   "harbor.artifact.list",
				Result: json.RawMessage(`{"row_count":5,"total":5,"sample_rows_returned":1}`),
				Handle: json.RawMessage(`{"handle_id":"` + testArtifactHandleID + `","total_rows":5,` +
					`"sample_rows":[` + string(sample) + `],` +
					`"fetch_more":{"drill_in":{"available":false,"rationale":"Result store is unavailable.","reason":"result_store_unavailable"},"native_pagination":{"available":false}}}`),
			})
		},
		"POST /api/v1/operations/result-query": func(w http.ResponseWriter, _ *http.Request) {
			queried = true
			w.WriteHeader(500)
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)

	stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--backplane", srv.URL)
	if err != nil {
		t.Fatalf("execute: %v; stderr=%s", err, stderr)
	}
	if queried {
		t.Fatal("must not call result-query when fetch_more.drill_in.available is false")
	}
	if !strings.Contains(stdout, "v1.0") || !strings.Contains(stdout, "showing 1 of 5 artifacts (incomplete; full result handle unavailable)") {
		t.Fatalf("expected sample row + incomplete notice:\n%s", stdout)
	}
}

// TestArtifactListJSONModeEmitsEnvelopeWithoutResultQuery — --json
// preserves the raw OperationResult envelope verbatim.
func TestArtifactListJSONModeEmitsEnvelopeWithoutResultQuery(t *testing.T) {
	queried := false
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, CallResult{
				Status: "ok",
				OpID:   "harbor.artifact.list",
				Result: json.RawMessage(`{"row_count":5,"total":5}`),
				Handle: json.RawMessage(`{"handle_id":"` + testArtifactHandleID + `","total_rows":5}`),
			})
		},
		"POST /api/v1/operations/result-query": func(w http.ResponseWriter, _ *http.Request) {
			queried = true
			w.WriteHeader(500)
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)

	stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--json", "--backplane", srv.URL)
	if err != nil {
		t.Fatalf("execute --json: %v; stderr=%s", err, stderr)
	}
	if queried {
		t.Fatal("--json mode must not call result-query")
	}
	var env CallResult
	if err := json.Unmarshal([]byte(stdout), &env); err != nil {
		t.Fatalf("--json stdout is not valid JSON: %v\n%s", err, stdout)
	}
	if env.Status != "ok" || !strings.Contains(string(env.Handle), testArtifactHandleID) {
		t.Fatalf("unexpected envelope: %+v", env)
	}
}

// TestFormatArtifactSizeEdgeCases — covers B, KiB, MiB, GiB, zero,
// negative, nil, and wrong-type inputs.
func TestFormatArtifactSizeEdgeCases(t *testing.T) {
	cases := []struct {
		in   any
		want string
	}{
		{float64(0), "0 B"},
		{float64(512), "512 B"},
		{float64(1024), "1.0 KiB"},
		{float64(1536), "1.5 KiB"},
		{float64(5 * 1024 * 1024), "5.0 MiB"},
		{float64(2 * 1024 * 1024 * 1024), "2.0 GiB"},
		{int64(2048), "2.0 KiB"},
		{float64(-1), "-"},
		{nil, "-"},
		{"1234", "-"},
	}
	for _, tc := range cases {
		if got := formatArtifactSize(tc.in); got != tc.want {
			t.Errorf("formatArtifactSize(%#v) = %q, want %q", tc.in, got, tc.want)
		}
	}
}

// TestArtifactListNullResultWithHandleStillFetchesRows — a reduced
// response with null result and a handle still pages the handle instead
// of reporting (0 artifacts).
func TestArtifactListNullResultWithHandleStillFetchesRows(t *testing.T) {
	row, _ := json.Marshal(makeArtifactRow([]string{"v2.0"}, "sha256:"+strings.Repeat("d", 64), 1024, "2026-12-15T00:00:00Z"))
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, CallResult{
				Status: "ok",
				OpID:   "harbor.artifact.list",
				Result: json.RawMessage(`null`),
				Handle: json.RawMessage(`{"handle_id":"` + testArtifactHandleID + `","total_rows":1}`),
			})
		},
		"POST /api/v1/operations/result-query": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, map[string]any{
				"handle_id":     testArtifactHandleID,
				"rows":          []json.RawMessage{row},
				"offset":        0,
				"limit":         50,
				"returned_rows": 1,
				"total_rows":    1,
				"stored_rows":   1,
				"truncated":     false,
			})
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)

	stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--backplane", srv.URL)
	if err != nil {
		t.Fatalf("execute: %v; stderr=%s", err, stderr)
	}
	if !strings.Contains(stdout, "v2.0") || strings.Contains(stdout, "(0 artifacts)") {
		t.Fatalf("expected artifact row from handle:\n%s", stdout)
	}
	if strings.Contains(stdout, "test-bearer") || strings.Contains(stderr, "test-bearer") {
		t.Fatalf("bearer token must never leak into output")
	}
}

// TestArtifactListShortPageAgainstHandleTotalFlagsIncomplete — when the
// handle reports total_rows=5 but result-query returns fewer rows, the
// table is marked incomplete instead of pretending the short list is complete.
func TestArtifactListShortPageAgainstHandleTotalFlagsIncomplete(t *testing.T) {
	row, _ := json.Marshal(makeArtifactRow([]string{"v1"}, "sha256:"+strings.Repeat("e", 64), 1024, "2026-12-15T00:00:00Z"))
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, CallResult{
				Status: "ok",
				OpID:   "harbor.artifact.list",
				Result: json.RawMessage(`{"row_count":5,"total":5}`),
				Handle: json.RawMessage(`{"handle_id":"` + testArtifactHandleID + `","total_rows":5,"fetch_more":{"drill_in":{"available":true},"native_pagination":{"available":false}}}`),
			})
		},
		"POST /api/v1/operations/result-query": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, map[string]any{
				"handle_id":     testArtifactHandleID,
				"rows":          []json.RawMessage{row},
				"offset":        0,
				"limit":         50,
				"returned_rows": 1,
				"total_rows":    1,
				"stored_rows":   1,
				"truncated":     false,
			})
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)

	stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--backplane", srv.URL)
	if err != nil {
		t.Fatalf("execute: %v; stderr=%s", err, stderr)
	}
	if !strings.Contains(stdout, "showing 1 of 5 artifacts (incomplete)") {
		t.Fatalf("expected incomplete notice when fewer rows arrive than handle total_rows:\n%s", stdout)
	}
}

// TestArtifactListDeliveryUnavailableNeverPrintsZeroArtifacts — when
// delivery is "unavailable" and result is null with no handle, never
// claim "(0 artifacts)".
func TestArtifactListDeliveryUnavailableNeverPrintsZeroArtifacts(t *testing.T) {
	delivery := "unavailable"
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 200, CallResult{
				Status:   "ok",
				OpID:     "harbor.artifact.list",
				Result:   json.RawMessage(`null`),
				Delivery: &delivery,
			})
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)

	stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--backplane", srv.URL)
	if err != nil {
		t.Fatalf("execute: %v; stderr=%s", err, stderr)
	}
	if strings.Contains(stdout, "(0 artifacts)") {
		t.Fatalf("delivery=unavailable must never print (0 artifacts):\n%s", stdout)
	}
	if !strings.Contains(stdout, "result unavailable: delivery was unavailable") || !strings.Contains(stdout, "delivery incomplete") {
		t.Fatalf("expected unavailable + delivery incomplete notice:\n%s", stdout)
	}
}

// TestArtifactListResultQuery403FallsBackToSamplesOrFailsClosed — HTTP
// 403 from result-query renders sample_rows with an explicit incomplete
// notice when samples exist, and fails closed with insufficient_role
// when no samples exist.
func TestArtifactListResultQuery403FallsBackToSamplesOrFailsClosed(t *testing.T) {
	t.Run("with sample rows", func(t *testing.T) {
		sample, _ := json.Marshal(makeArtifactRow([]string{"v1.0"}, "sha256:"+strings.Repeat("f", 64), 2048, "2026-12-15T00:00:00Z"))
		srv := mockBackplane(t, map[string]mockHandler{
			"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
				writeJSON(t, w, 200, CallResult{
					Status: "ok",
					OpID:   "harbor.artifact.list",
					Result: json.RawMessage(`{"row_count":5,"total":5}`),
					Handle: json.RawMessage(`{"handle_id":"` + testArtifactHandleID + `","total_rows":5,` +
						`"sample_rows":[` + string(sample) + `],` +
						`"fetch_more":{"drill_in":{"available":true},"native_pagination":{"available":false}}}`),
				})
			},
			"POST /api/v1/operations/result-query": func(w http.ResponseWriter, _ *http.Request) {
				writeJSON(t, w, 403, map[string]any{"detail": "Insufficient role: operator required"})
			},
		})
		defer srv.Close()
		primeToken(t, srv.URL)

		stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--backplane", srv.URL)
		if err != nil {
			t.Fatalf("execute: %v; stderr=%s", err, stderr)
		}
		if !strings.Contains(stdout, "v1.0") || !strings.Contains(stdout, "HTTP 403") || !strings.Contains(stdout, "incomplete") {
			t.Fatalf("expected sample row + 403 incomplete notice:\n%s", stdout)
		}
	})

	t.Run("without sample rows fails closed", func(t *testing.T) {
		srv := mockBackplane(t, map[string]mockHandler{
			"POST /api/v1/operations/call": func(w http.ResponseWriter, _ *http.Request) {
				writeJSON(t, w, 200, CallResult{
					Status: "ok",
					OpID:   "harbor.artifact.list",
					Result: json.RawMessage(`{"row_count":5,"total":5}`),
					Handle: json.RawMessage(`{"handle_id":"` + testArtifactHandleID + `","total_rows":5,` +
						`"fetch_more":{"drill_in":{"available":true},"native_pagination":{"available":false}}}`),
				})
			},
			"POST /api/v1/operations/result-query": func(w http.ResponseWriter, _ *http.Request) {
				writeJSON(t, w, 403, map[string]any{"detail": "Insufficient role: operator required"})
			},
		})
		defer srv.Close()
		primeToken(t, srv.URL)

		stdout, stderr, err := runArtifactListCmd(t, "library", "app", "--target", "prod-harbor", "--backplane", srv.URL)
		if err == nil {
			t.Fatalf("expected fail-closed 403 error; stdout=%q stderr=%q", stdout, stderr)
		}
		if !strings.Contains(stderr, "insufficient_role") || strings.Contains(stdout, "(0 artifacts)") {
			t.Fatalf("expected insufficient_role without (0 artifacts); stdout=%q stderr=%q", stdout, stderr)
		}
	})
}
