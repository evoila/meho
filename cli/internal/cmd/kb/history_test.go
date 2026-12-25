// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package kb

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/evoila/meho/cli/internal/api"
)

const (
	oldRevision = "33333333-3333-3333-3333-333333333333"
	nowRevision = "44444444-4444-4444-4444-444444444444"
)

// serveKb starts a backplane double that answers each "METHOD path" with
// one status and body, and fails the test on any other request.
func serveKb(t *testing.T, answers map[string]string, status int, onBody func(string)) string {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, ok := answers[r.Method+" "+r.URL.RequestURI()]
		if !ok {
			t.Errorf("unexpected request: %s %s", r.Method, r.URL.RequestURI())
			w.WriteHeader(http.StatusTeapot)
			return
		}
		if onBody != nil && r.Method == http.MethodPost {
			raw, _ := io.ReadAll(r.Body)
			onBody(string(raw))
		}
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodPost || len(answers) == 1 {
			w.WriteHeader(status)
		}
		fmt.Fprint(w, body)
	}))
	t.Cleanup(srv.Close)
	seedXDGAndToken(t, srv.URL)
	return srv.URL
}

func TestRunHistoryListsRevisionsAndTheNextPage(t *testing.T) {
	page := fmt.Sprintf(`{"slug":"x","entry_id":%q,"current_revision_id":%q,"next_before":2,"revisions":[
	 {"revision_id":%q,"revision_number":3,"created_at":"2026-01-02T03:04:05Z","written_by":"ana\u001b[31m",
	  "origin":"write","body_changed":true,"metadata_changed":false,"restored_from":%q},
	 {"revision_id":%q,"revision_number":2,"created_at":"2026-01-01T00:00:00Z","written_by":null,
	  "origin":"write","body_changed":true,"metadata_changed":null,"restored_from":null}]}`,
		stubEntryID, nowRevision, nowRevision, oldRevision, oldRevision)
	url := serveKb(t, map[string]string{"GET /api/v1/kb/x/revisions?before=9&limit=2": page}, 200, nil)
	cmd, stdout, stderr := newRunCmd(t)
	if err := runHistory(cmd, historyOptions{Slug: "x", Limit: 2, Before: 9, BackplaneOverride: url}); err != nil {
		t.Fatalf("runHistory: %v; stderr=%s", err, stderr.String())
	}
	for _, want := range []string{"(current)", "(restored from " + oldRevision + ")", "not known", "text, ?",
		`ana\x1b[31m`, "meho kb history x --before 2"} {
		if !strings.Contains(stdout.String(), want) {
			t.Errorf("missing %q in %q", want, stdout.String())
		}
	}
}

func TestHistoryVerbsRefuseBadInputBeforeAnyRequest(t *testing.T) {
	cases := map[string]struct {
		run  func(*testing.T) string
		want string
	}{
		"limit": {func(t *testing.T) string {
			cmd, _, stderr := newRunCmd(t)
			_ = runHistory(cmd, historyOptions{Slug: "x", Limit: 101})
			return stderr.String()
		}, "--limit must be between"},
		"before zero": {func(t *testing.T) string {
			// Through the real flags: only they know that 0 was typed.
			_, _, stderr := newRunCmd(t)
			cmd := newHistoryCmd()
			cmd.SetErr(stderr)
			cmd.SetArgs([]string{"x", "--before", "0"})
			_ = cmd.Execute()
			return stderr.String()
		}, "--before must be a revision number"},
		"diff without revision": {func(t *testing.T) string {
			cmd, _, stderr := newRunCmd(t)
			_ = runDiff(cmd, historyOptions{Slug: "x"})
			return stderr.String()
		}, "--revision is required"},
		"restore with a bad id": {func(t *testing.T) string {
			cmd, _, stderr := newRunCmd(t)
			_ = runRestore(cmd, historyOptions{Slug: "x", Revision: "7"})
			return stderr.String()
		}, "--revision must be a revision id"},
		"show with an empty id": {func(t *testing.T) string {
			cmd, _, stderr := newRunCmd(t)
			_ = runShowRevision(cmd, historyOptions{Slug: "x"})
			return stderr.String()
		}, "--revision is required"},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			if got := tc.run(t); !strings.Contains(got, tc.want) {
				t.Errorf("stderr = %q; want %q", got, tc.want)
			}
		})
	}
}

func TestRunDiffShowsTextAndHeaderChanges(t *testing.T) {
	diff := fmt.Sprintf(`{"slug":"x","from_revision_id":%q,"from_revision_number":1,"to_revision_id":%q,
	 "to_revision_number":2,"body_changed":true,"body_diff":"-old\n+new","body_diff_truncated":true,
	 "metadata_changes":[{"key":"status","change":"changed","before":"candidate","after":"confirmed"}]}`,
		oldRevision, nowRevision)
	url := serveKb(t, map[string]string{
		"GET /api/v1/kb/x/revisions/" + oldRevision + "/diff?against=" + nowRevision: diff,
	}, 200, nil)
	cmd, stdout, stderr := newRunCmd(t)
	opts := historyOptions{Slug: "x", Revision: oldRevision, Against: nowRevision, BackplaneOverride: url}
	if err := runDiff(cmd, opts); err != nil {
		t.Fatalf("runDiff: %v; stderr=%s", err, stderr.String())
	}
	for _, want := range []string{"-old\n+new", "was cut", `header status changed: "candidate" -> "confirmed"`} {
		if !strings.Contains(stdout.String(), want) {
			t.Errorf("missing %q in %q", want, stdout.String())
		}
	}
}

func restoredEntry(t *testing.T) string {
	t.Helper()
	entry := newKbEntry(t, "x", "old text")
	id := mustParseUUID(t, nowRevision)
	entry.RevisionId = &id
	raw, err := json.Marshal(entry)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func TestRunRestoreReadsTheCurrentRevisionWhenNoneIsNamed(t *testing.T) {
	var sent api.KbRestoreRequest
	entry := restoredEntry(t)
	url := serveKb(t, map[string]string{
		"GET /api/v1/kb/x": entry, "POST /api/v1/kb/x/restore": entry,
	}, 200, func(raw string) { _ = json.Unmarshal([]byte(raw), &sent) })
	cmd, stdout, stderr := newRunCmd(t)
	if err := runRestore(cmd, historyOptions{Slug: "x", Revision: oldRevision, BackplaneOverride: url}); err != nil {
		t.Fatalf("runRestore: %v; stderr=%s", err, stderr.String())
	}
	if sent.RevisionId.String() != oldRevision || sent.ExpectedRevision.String() != nowRevision {
		t.Errorf("sent %+v", sent)
	}
	if !strings.Contains(stdout.String(), "the new revision is "+nowRevision) {
		t.Errorf("stdout = %q", stdout.String())
	}
}

func TestRunRestoreFailsWhenTheEntryChanged(t *testing.T) {
	stale := fmt.Sprintf(`{"detail":{"error":"stale_revision","slug":"x","cause":"stale","current_revision_id":%q}}`, nowRevision)
	url := serveKb(t, map[string]string{"POST /api/v1/kb/x/restore": stale}, 409, nil)
	cmd, stdout, stderr := newRunCmd(t)
	opts := historyOptions{Slug: "x", Revision: oldRevision, ExpectedRevision: oldRevision, BackplaneOverride: url}
	if err := runRestore(cmd, opts); err == nil {
		t.Fatal("expected an error")
	}
	if stdout.Len() != 0 || !strings.Contains(stderr.String(), "changed after the revision you read") {
		t.Errorf("stdout=%q stderr=%q", stdout.String(), stderr.String())
	}
}

func TestRunShowRevision(t *testing.T) {
	path := "GET /api/v1/kb/x/revisions/" + oldRevision
	t.Run("prints the old text", func(t *testing.T) {
		url := serveKb(t, map[string]string{path: `{"body":"old text\n"}`}, 200, nil)
		cmd, stdout, _ := newRunCmd(t)
		if err := runShowRevision(cmd, historyOptions{Slug: "x", Revision: oldRevision, BackplaneOverride: url}); err != nil {
			t.Fatal(err)
		}
		if stdout.String() != "old text\n" {
			t.Errorf("stdout = %q", stdout.String())
		}
	})
	for name, answer := range map[string]struct {
		status int
		body   string
	}{"not found": {404, `{"detail":"revision_not_found"}`}, "not JSON": {200, "<html>"}} {
		t.Run(name, func(t *testing.T) {
			url := serveKb(t, map[string]string{path: answer.body}, answer.status, nil)
			cmd, stdout, _ := newRunCmd(t)
			err := runShowRevision(cmd, historyOptions{Slug: "x", Revision: oldRevision, BackplaneOverride: url})
			if err == nil || stdout.Len() != 0 {
				t.Errorf("err=%v stdout=%q", err, stdout.String())
			}
		})
	}
}

func TestSearchModeOnTheWireAndInTheAnswer(t *testing.T) {
	if body := buildSearchBody(searchOptions{Query: "q", Mode: "ranked"}); body.Mode != nil {
		t.Errorf("a ranked search must not send mode: %v", *body.Mode)
	}
	var sent api.RetrieveRequest
	url := serveKb(t, map[string]string{
		"POST /api/v1/retrieve": `{"hits":[],"query_duration_ms":1,"mode":"exact","complete":false}`,
	}, 200, func(raw string) { _ = json.Unmarshal([]byte(raw), &sent) })
	cmd, stdout, stderr := newRunCmd(t)
	if err := runSearch(cmd, searchOptions{Query: "192.0.2.14", Mode: "exact", BackplaneOverride: url}); err != nil {
		t.Fatalf("runSearch: %v; stderr=%s", err, stderr.String())
	}
	if sent.Mode == nil || *sent.Mode != api.RetrieveRequestModeExact {
		t.Errorf("mode on the wire = %v", sent.Mode)
	}
	if !strings.Contains(stdout.String(), "mode: exact") || !strings.Contains(stdout.String(), "not every matching entry") {
		t.Errorf("stdout = %q", stdout.String())
	}
	cmd, _, stderr = newRunCmd(t)
	if err := runSearch(cmd, searchOptions{Query: "q", Mode: "fuzzy"}); err == nil {
		t.Errorf("expected --mode to be refused; stderr=%q", stderr.String())
	}
}
