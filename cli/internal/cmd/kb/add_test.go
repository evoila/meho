// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package kb

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/evoila/meho/cli/internal/api"
)

// TestRunAddRejectsEmptySlug — empty slug short-circuits before the
// body parsing path so the operator sees the slug hint first.
func TestRunAddRejectsEmptySlug(t *testing.T) {
	cmd, _, stderr := newRunCmd(t)
	err := runAdd(cmd, addOptions{Slug: "", BodyArg: "x"})
	if err == nil {
		t.Fatalf("expected error for empty slug")
	}
	if !strings.Contains(stderr.String(), "non-empty <slug>") {
		t.Errorf("expected slug hint; got %q", stderr.String())
	}
}

// TestRunAddRejectsEmptyBody — empty --body is caught at the runner.
func TestRunAddRejectsEmptyBody(t *testing.T) {
	cmd, _, stderr := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	err := runAdd(cmd, addOptions{Slug: "x", BodyArg: ""})
	if err == nil {
		t.Fatalf("expected error for empty body")
	}
	if !strings.Contains(stderr.String(), "--body") {
		t.Errorf("expected --body hint; got %q", stderr.String())
	}
}

// TestRunAddRejectsBadMetadata — malformed --metadata surfaces a
// CLI-side error rather than a 422.
func TestRunAddRejectsBadMetadata(t *testing.T) {
	cmd, _, stderr := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	err := runAdd(cmd, addOptions{Slug: "x", BodyArg: "body", MetadataArg: "missing-equals"})
	if err == nil {
		t.Fatalf("expected error for malformed --metadata")
	}
	if !strings.Contains(stderr.String(), "metadata") {
		t.Errorf("expected metadata hint; got %q", stderr.String())
	}
}

// TestRunAddHappyPath — the runner POSTs the right body and renders
// the success summary. The handler decodes the wire body into the
// generated `api.KbEntryCreate` to pin the migration's "no
// consumer-side request-body duplicate" claim.
func TestRunAddHappyPath(t *testing.T) {
	var bodyOnWire api.KbEntryCreate
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			t.Errorf("expected POST; got %s", r.Method)
		}
		raw, _ := io.ReadAll(r.Body)
		readJSONBodyOf(t, raw, &bodyOnWire)
		w.Header().Set("Content-Type", "application/json")
		entry := newKbEntry(t, bodyOnWire.Slug, bodyOnWire.Body)
		entry.Metadata = map[string]any{"owner": "ops"}
		w.WriteHeader(http.StatusCreated)
		_ = json.NewEncoder(w).Encode(entry)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, stdout, stderr := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	err := runAdd(cmd, addOptions{
		Slug:              "new-slug",
		BodyArg:           "body content",
		MetadataArg:       "owner=ops",
		BackplaneOverride: srv.URL,
	})
	if err != nil {
		t.Fatalf("runAdd: %v; stderr=%s", err, stderr.String())
	}
	if bodyOnWire.Slug != "new-slug" {
		t.Errorf("expected slug in body; got %+v", bodyOnWire)
	}
	if bodyOnWire.Body != "body content" {
		t.Errorf("expected body in request; got %+v", bodyOnWire)
	}
	if bodyOnWire.Metadata == nil {
		t.Fatalf("expected metadata pointer set; got nil")
	}
	md := *bodyOnWire.Metadata
	if md["owner"] != "ops" {
		t.Errorf("expected owner=ops in metadata; got %+v", md)
	}
	if !strings.Contains(stdout.String(), "created kb entry") {
		t.Errorf("expected success line; got %q", stdout.String())
	}
}

// TestRunAddOmitsMetadataWhenAbsent — without --metadata the JSON
// body's `metadata` key arrives as `null` (the generated
// KbEntryCreate field is `*map[string]interface{}` with no
// omitempty tag), which the substrate treats equivalently to
// "missing" — the model_validator falls through to the {} default.
// Pre-migration this was tested as "field absent"; post-migration
// the wire shape carries `null` instead, both being acceptable to
// the FastAPI side.
func TestRunAddOmitsMetadataWhenAbsent(t *testing.T) {
	var rawBody bytes.Buffer
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, r *http.Request) {
		if _, err := rawBody.ReadFrom(r.Body); err != nil {
			t.Fatalf("read body: %v", err)
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusCreated)
		_ = json.NewEncoder(w).Encode(newKbEntry(t, "x", ""))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, _, _ := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	if err := runAdd(cmd, addOptions{Slug: "x", BodyArg: "b", BackplaneOverride: srv.URL}); err != nil {
		t.Fatalf("runAdd: %v", err)
	}
	body := rawBody.String()
	// Confirm we never sent metadata as an empty-string or
	// otherwise-confused shape. The wire carries either
	// `"metadata":null` (acceptable to the backend's {} default)
	// or no metadata key at all; both are acceptable, the
	// load-bearing property is "operator gets the backend default".
	if strings.Contains(body, `"metadata":{}`) {
		t.Errorf("expected metadata absent or null, not empty object; got %s", body)
	}
}

// TestRunAddJSONHappyPath — --json emits the round-tripped entry.
func TestRunAddJSONHappyPath(t *testing.T) {
	entry := newKbEntry(t, "x", "y")
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusCreated)
		_ = json.NewEncoder(w).Encode(entry)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, stdout, _ := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	if err := runAdd(cmd, addOptions{Slug: "x", BodyArg: "y", JSONOut: true, BackplaneOverride: srv.URL}); err != nil {
		t.Fatalf("runAdd --json: %v", err)
	}
	var decoded api.KbEntry
	if err := json.Unmarshal(stdout.Bytes(), &decoded); err != nil {
		t.Fatalf("stdout not JSON: %v; %q", err, stdout.String())
	}
	if decoded.Slug != "x" || decoded.Body != "y" {
		t.Errorf("decode: %+v", decoded)
	}
}

// TestRunAddUpdatedPath200 — the backplane answers 200 when it
// overwrote an existing slug in place (#1845). The write succeeded,
// so the verb must exit 0 and say "updated", not fall through to
// unexpected_response (#4086).
func TestRunAddUpdatedPath200(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_ = json.NewEncoder(w).Encode(newKbEntry(t, "existing-slug", "new body"))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, stdout, stderr := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	err := runAdd(cmd, addOptions{
		Slug: "existing-slug", BodyArg: "new body", BackplaneOverride: srv.URL,
	})
	if err != nil {
		t.Fatalf("runAdd on 200: %v; stderr=%s", err, stderr.String())
	}
	if !strings.Contains(stdout.String(), `updated kb entry "existing-slug"`) {
		t.Errorf("expected updated line; got %q", stdout.String())
	}
	if strings.Contains(stdout.String(), "created kb entry") {
		t.Errorf("200 must not be reported as created; got %q", stdout.String())
	}
}

// TestRunAddJSONUpdatedPath200 — --json emits the round-tripped
// entry on 200 exactly as it does on 201.
func TestRunAddJSONUpdatedPath200(t *testing.T) {
	entry := newKbEntry(t, "x", "y")
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_ = json.NewEncoder(w).Encode(entry)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, stdout, _ := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	if err := runAdd(cmd, addOptions{Slug: "x", BodyArg: "y", JSONOut: true, BackplaneOverride: srv.URL}); err != nil {
		t.Fatalf("runAdd --json on 200: %v", err)
	}
	var decoded api.KbEntry
	if err := json.Unmarshal(stdout.Bytes(), &decoded); err != nil {
		t.Fatalf("stdout not JSON: %v; %q", err, stdout.String())
	}
	if decoded.Slug != "x" || decoded.Body != "y" {
		t.Errorf("decode: %+v", decoded)
	}
}

// TestRunAdd403SurfacesInsufficientRole — operator-role JWT lands
// as 403; the CLI must classify it as insufficient_role exit 5.
func TestRunAdd403SurfacesInsufficientRole(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusForbidden)
		fmt.Fprint(w, `{"detail":"Insufficient role: tenant_admin required"}`)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, _, stderr := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	err := runAdd(cmd, addOptions{Slug: "x", BodyArg: "y", BackplaneOverride: srv.URL})
	if err == nil {
		t.Fatalf("expected error")
	}
	if !strings.Contains(stderr.String(), "tenant_admin required") {
		t.Errorf("expected required-role hint; got %q", stderr.String())
	}
	type ec interface{ ExitCode() int }
	if x, ok := err.(ec); !ok || x.ExitCode() != 5 {
		t.Errorf("expected ExitCode 5; got %v", err)
	}
}

// TestRunAdd422SurfacesValidationDetail — 422 from invalid_slug
// must include the backend's detail string so operators see why.
func TestRunAdd422SurfacesValidationDetail(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusUnprocessableEntity)
		fmt.Fprint(w, `{"detail":"slug 'BAD' does not match SLUG_PATTERN"}`)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, _, stderr := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	err := runAdd(cmd, addOptions{Slug: "BAD", BodyArg: "y", BackplaneOverride: srv.URL})
	if err == nil {
		t.Fatalf("expected error")
	}
	if !strings.Contains(stderr.String(), "invalid request") {
		t.Errorf("expected invalid request hint; got %q", stderr.String())
	}
	// Tighten the assertion: the CLI's value-add over a raw curl is
	// surfacing the backend's `detail` payload so operators see *what*
	// was wrong (which field, which pattern). A regression that
	// swallows the detail would still pass the "invalid request"
	// check alone — assert the substrate's pattern-mismatch string
	// survives the round-trip into stderr.
	if !strings.Contains(stderr.String(), "SLUG_PATTERN") {
		t.Errorf("expected backend detail to survive into stderr; got %q", stderr.String())
	}
}

// TestRunAddReadsBodyFromStdin — --body @- pipes content through
// cmd.InOrStdin().
func TestRunAddReadsBodyFromStdin(t *testing.T) {
	var bodyOnWire api.KbEntryCreate
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		readJSONBodyOf(t, raw, &bodyOnWire)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusCreated)
		_ = json.NewEncoder(w).Encode(newKbEntry(t, "x", "from stdin"))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, _, _ := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString("from stdin\n"))
	if err := runAdd(cmd, addOptions{Slug: "x", BodyArg: "@-", BackplaneOverride: srv.URL}); err != nil {
		t.Fatalf("runAdd: %v", err)
	}
	if bodyOnWire.Body != "from stdin" {
		t.Errorf("expected stdin body; got %+v", bodyOnWire)
	}
}

// TestRunAddRejectsSuccessWithoutJSONPayload pins the JSON200 /
// JSON201 nil-guard (M2). The generated
// `ParseCreateKbApiV1KbPostResponse` only populates those fields
// when the response carries Content-Type with `json` AND the
// matching status; a backplane / proxy that returns 200 or 201 with
// a missing or mistyped content-type leaves the field nil. Without
// the guard, `--json` would emit `null` and the summary mode would
// silently no-op (printAddSummary nil-guards) — phantom success.
// The verb must instead route to output.Unexpected (exit 4).
func TestRunAddRejectsSuccessWithoutJSONPayload(t *testing.T) {
	for _, status := range []int{http.StatusOK, http.StatusCreated} {
		t.Run(fmt.Sprintf("%d", status), func(t *testing.T) {
			mux := http.NewServeMux()
			mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, _ *http.Request) {
				// Deliberately omit Content-Type so the generated
				// parser leaves JSON200 / JSON201 nil. Body content
				// is irrelevant for the guard's behaviour.
				w.WriteHeader(status)
				_, _ = w.Write([]byte("not-json"))
			})
			srv := httptest.NewServer(mux)
			defer srv.Close()
			seedXDGAndToken(t, srv.URL)

			cmd, stdout, stderr := newRunCmd(t)
			cmd.SetIn(bytes.NewBufferString(""))
			err := runAdd(cmd, addOptions{
				Slug: "x", BodyArg: "y", BackplaneOverride: srv.URL,
			})
			if err == nil {
				t.Fatalf("expected error on %d without JSON payload", status)
			}
			if !strings.Contains(stderr.String(), "unexpected_response") {
				t.Errorf("expected unexpected_response classification; got %q", stderr.String())
			}
			want := fmt.Sprintf("HTTP %d without a kb entry payload", status)
			if !strings.Contains(stderr.String(), want) {
				t.Errorf("expected detail %q; got %q", want, stderr.String())
			}
			if stdout.Len() != 0 {
				t.Errorf("expected no stdout on guard failure; got %q", stdout.String())
			}
			type ec interface{ ExitCode() int }
			if x, ok := err.(ec); !ok || x.ExitCode() != 4 {
				t.Errorf("expected ExitCode 4; got %v", err)
			}
		})
	}
}

// TestAddCmdHelpMentionsBodyAndMetadata — the cobra help text must
// surface --body and --metadata so operators discover the inputs.
func TestAddCmdHelpMentionsBodyAndMetadata(t *testing.T) {
	cmd := newAddCmd()
	var buf bytes.Buffer
	cmd.SetOut(&buf)
	cmd.SetErr(&buf)
	cmd.SetArgs([]string{"--help"})
	// --help short-circuits with err=nil per cobra's conventions.
	if err := cmd.Execute(); err != nil {
		t.Fatalf("help: %v", err)
	}
	// Case-insensitive checks — cobra renders "Tenant_admin only —
	// operator-role JWT lands as 403"; the comparison reads through
	// strings.ToLower so the test doesn't pin to the description's
	// chosen capitalisation.
	lower := strings.ToLower(buf.String())
	for _, want := range []string{
		"--body", "--metadata", "tenant_admin",
		"created (http 201)", "updated (http 200)",
	} {
		if !strings.Contains(lower, want) {
			t.Errorf("expected help to mention %q; got %q", want, buf.String())
		}
	}
}

const testRevisionID = "11111111-2222-3333-4444-555555555555"

// TestRunAddSendsExpectedRevision — the revision the operator read is
// sent in the POST body.
func TestRunAddSendsExpectedRevision(t *testing.T) {
	var got map[string]any
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&got)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_ = json.NewEncoder(w).Encode(newKbEntry(t, "existing-slug", "new body"))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, _, stderr := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	err := runAdd(cmd, addOptions{
		Slug: "existing-slug", BodyArg: "new body", ExpectedRevision: testRevisionID,
		BackplaneOverride: srv.URL,
	})
	if err != nil {
		t.Fatalf("runAdd: %v; stderr=%s", err, stderr.String())
	}
	if got["expected_revision"] != testRevisionID {
		t.Errorf("expected_revision on the wire = %v; want %s", got["expected_revision"], testRevisionID)
	}
}

// TestRunAddRejectsBadExpectedRevision — a value that is not a UUID is
// refused before any request.
func TestRunAddRejectsBadExpectedRevision(t *testing.T) {
	cmd, _, stderr := newRunCmd(t)
	err := runAdd(cmd, addOptions{Slug: "x", BodyArg: "y", ExpectedRevision: "not-a-uuid"})
	if err == nil {
		t.Fatalf("expected error")
	}
	if !strings.Contains(stderr.String(), "--expected-revision must be a revision id") {
		t.Errorf("expected revision hint; got %q", stderr.String())
	}
}

// TestRunAdd409ShowsCurrentRevisionAndChanges — a stale write shows the
// current revision, who changed it, and what changed.
func TestRunAdd409ShowsCurrentRevisionAndChanges(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusConflict)
		fmt.Fprintf(w, `{"detail":{"error":"stale_revision","slug":"x","cause":"stale",`+
			`"current_revision_id":%q,"current_revision_number":3,"changed_by":"someone",`+
			`"changed_at":"2026-11-07T10:00:00Z","changed_metadata_keys":["tags"],`+
			`"body_diff":"-old line\n+new line","body_diff_truncated":true}}`, testRevisionID)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, _, stderr := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	err := runAdd(cmd, addOptions{Slug: "x", BodyArg: "y", BackplaneOverride: srv.URL})
	if err == nil {
		t.Fatalf("expected error")
	}
	for _, want := range []string{
		testRevisionID, "revision 3", "changed by: someone", "tags", "+new line",
		"the list of changes was cut", "--expected-revision " + testRevisionID,
	} {
		if !strings.Contains(stderr.String(), want) {
			t.Errorf("stderr missing %q; got %q", want, stderr.String())
		}
	}
}

// TestRunAdd409WithoutDetailFallsBack — a 409 with another body is
// still reported, with the raw body.
func TestRunAdd409WithoutDetailFallsBack(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusConflict)
		fmt.Fprint(w, `{"detail":"other_conflict"}`)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, _, stderr := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	err := runAdd(cmd, addOptions{Slug: "x", BodyArg: "y", BackplaneOverride: srv.URL})
	if err == nil {
		t.Fatalf("expected error")
	}
	if !strings.Contains(stderr.String(), "HTTP 409") || !strings.Contains(stderr.String(), "other_conflict") {
		t.Errorf("expected raw 409 body; got %q", stderr.String())
	}
}

// TestRunAddSendsTagsAsJSONArray — both `--metadata 'tags=a b c'` and
// repeatable `--tag` flags send `metadata.tags` as a JSON list of
// strings on the wire so the backplane lesson-header check accepts them
// (#8159).
func TestRunAddSendsTagsAsJSONArray(t *testing.T) {
	cases := []struct {
		name     string
		args     []string
		wantTags []string
		wantType string
	}{
		{
			name:     "metadata tags space separated",
			args:     []string{"lesson-1", "--body", "text", "--metadata", "tags=a b c"},
			wantTags: []string{"a", "b", "c"},
		},
		{
			name:     "repeatable --tag flag",
			args:     []string{"lesson-2", "--body", "text", "--tag", "harbor", "--tag", "digest"},
			wantTags: []string{"harbor", "digest"},
		},
		{
			name:     "metadata plus --tag merged",
			args:     []string{"lesson-3", "--body", "text", "--metadata", "type=lesson,tags=a b", "--tag", "b", "--tag", "c"},
			wantTags: []string{"a", "b", "c"},
			wantType: "lesson",
		},
		{
			name:     "empty metadata tags sends empty JSON array",
			args:     []string{"lesson-4", "--body", "text", "--metadata", "tags="},
			wantTags: []string{},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var rawBody []byte
			mux := http.NewServeMux()
			mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, r *http.Request) {
				rawBody, _ = io.ReadAll(r.Body)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusCreated)
				_ = json.NewEncoder(w).Encode(newKbEntry(t, tc.args[0], "text"))
			})
			srv := httptest.NewServer(mux)
			defer srv.Close()
			seedXDGAndToken(t, srv.URL)

			cmd := newAddCmd()
			var stdout, stderr bytes.Buffer
			cmd.SetOut(&stdout)
			cmd.SetErr(&stderr)
			cmd.SetIn(bytes.NewBufferString(""))
			cmd.SetArgs(append(tc.args, "--backplane", srv.URL))
			if err := cmd.Execute(); err != nil {
				t.Fatalf("execute kb add: %v; stderr=%s", err, stderr.String())
			}

			var decoded struct {
				Metadata map[string]any `json:"metadata"`
			}
			if err := json.Unmarshal(rawBody, &decoded); err != nil {
				t.Fatalf("unmarshal wire body: %v (%s)", err, string(rawBody))
			}
			rawTags, exists := decoded.Metadata["tags"]
			if !exists {
				t.Fatalf("wire metadata missing tags key: %s", string(rawBody))
			}
			tagList, ok := rawTags.([]any)
			if !ok {
				t.Fatalf("wire metadata.tags must be a JSON array, got %T (%s)", rawTags, string(rawBody))
			}
			if len(tagList) != len(tc.wantTags) {
				t.Fatalf("wire tags = %v, want %v", tagList, tc.wantTags)
			}
			for i, want := range tc.wantTags {
				if tagList[i] != want {
					t.Errorf("wire tags[%d] = %v, want %q", i, tagList[i], want)
				}
			}
			if tc.wantType != "" && decoded.Metadata["type"] != tc.wantType {
				t.Errorf("wire metadata.type = %v, want %q", decoded.Metadata["type"], tc.wantType)
			}
		})
	}
}

// TestRunAddAllEmptyTagFlagLeavesMetadataUnset — `--tag ""` alone does
// not send an empty metadata object.
func TestRunAddAllEmptyTagFlagLeavesMetadataUnset(t *testing.T) {
	var rawBody bytes.Buffer
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/kb", func(w http.ResponseWriter, r *http.Request) {
		_, _ = rawBody.ReadFrom(r.Body)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusCreated)
		_ = json.NewEncoder(w).Encode(newKbEntry(t, "x", "b"))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, _, stderr := newRunCmd(t)
	cmd.SetIn(bytes.NewBufferString(""))
	if err := runAdd(cmd, addOptions{
		Slug: "x", BodyArg: "b", TagsArg: []string{"", "   "}, BackplaneOverride: srv.URL,
	}); err != nil {
		t.Fatalf("runAdd: %v; stderr=%s", err, stderr.String())
	}
	if strings.Contains(rawBody.String(), `"tags"`) {
		t.Errorf("expected no tags on wire for all-empty --tag; got %s", rawBody.String())
	}
}
