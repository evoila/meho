// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package runnerprincipal

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/spf13/cobra"
)

const (
	listItemJSON = `{"source":"list","check_ref":"chk-1","name":null,"target_name":"site-nas",` +
		`"op_id":"nas.status","status":"active","interval_seconds":null,"cron_expr":null,` +
		`"last_state":null,"last_evaluated_at":null}`
	sensorItemJSON = `{"source":"sensor","check_ref":"33333333-3333-3333-3333-333333333333",` +
		`"name":"disk\u001b[2J","target_name":"site-nas","op_id":"nas.disk","status":"paused",` +
		`"interval_seconds":60,"cron_expr":null,"last_state":"critical",` +
		`"last_evaluated_at":"2026-12-01T10:00:00+01:00"}`
	cronItemJSON = `{"source":"sensor","check_ref":"44444444-4444-4444-4444-444444444444",` +
		`"name":"nightly","target_name":null,"op_id":"nas.disk","status":"active",` +
		`"interval_seconds":null,"cron_expr":"0 2 * * *","last_state":"unknown","last_evaluated_at":null}`
	resultsJSON = `{"items":[{"result_uid":"r2","check_ref":"chk-1","sensor_name":null,` +
		`"op_id":"nas.status","status":"error","error":"ConnectError","received_at":"2026-12-01T10:00:00Z"},` +
		`{"result_uid":"r1","check_ref":"33333333-3333-3333-3333-333333333333","sensor_name":"disk",` +
		`"op_id":"nas.disk","status":"ok","error":null,"received_at":"2026-12-01T09:59:00Z"}],` +
		`"next_cursor":"b2xk"}`
)

// recordingServer answers each request with answer and keeps the query of each.
func recordingServer(t *testing.T, path string, answer func(url.Values) (int, string)) (string, *[]url.Values) {
	t.Helper()
	var queries []url.Values
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.EscapedPath() != path {
			t.Errorf("unexpected request %s %s", r.Method, r.URL.EscapedPath())
		}
		queries = append(queries, r.URL.Query())
		status, body := answer(r.URL.Query())
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_, _ = w.Write([]byte(body))
	}))
	t.Cleanup(srv.Close)
	seedLogin(t, srv.URL)
	return srv.URL, &queries
}

// failCommand runs a command that must fail and returns its output and error text.
func failCommand(t *testing.T, cmd *cobra.Command, args ...string) (string, string) {
	t.Helper()
	var stdout, stderr bytes.Buffer
	cmd.SetOut(&stdout)
	cmd.SetErr(&stderr)
	cmd.SetContext(t.Context())
	cmd.SetArgs(args)
	if err := cmd.Execute(); err == nil {
		t.Fatalf("%s %v must fail; stdout=%s", cmd.Name(), args, stdout.String())
	}
	return stdout.String(), stderr.String()
}

func TestChecksReadsEveryPageAndPrintsOneTable(t *testing.T) {
	backplaneURL, queries := recordingServer(t, "/api/v1/runner-principals/site-a/checks",
		func(q url.Values) (int, string) {
			switch q.Get("cursor") {
			case "":
				return http.StatusOK, `{"items":[` + listItemJSON + `],"next_cursor":"p2"}`
			case "p2":
				return http.StatusOK, `{"items":[` + sensorItemJSON + `],"next_cursor":"p3"}`
			default:
				return http.StatusOK, `{"items":[` + cronItemJSON + `],"next_cursor":null}`
			}
		})

	out := runCommand(t, newChecksCmd(), backplaneURL, "site-a")

	lines := strings.Split(strings.TrimSpace(out), "\n")
	if len(lines) != 4 || len(*queries) != 3 {
		t.Fatalf("want a header and 3 rows from 3 pages, got %d pages:\n%s", len(*queries), out)
	}
	if got := strings.Fields(lines[1]); strings.Join(got, " ") !=
		"list - site-nas nas.status loop active - - chk-1" {
		t.Errorf("list item row: %q", lines[1])
	}
	for _, want := range []string{"site-nas", "60s", "paused", "critical", "2026-12-01T09:00:00Z", "33333333-"} {
		if !strings.Contains(lines[2], want) {
			t.Errorf("sensor row lacks %q: %q", want, lines[2])
		}
	}
	if !strings.Contains(lines[3], "cron 0 2 * * *") {
		t.Errorf("a stored cron schedule is shown: %q", lines[3])
	}
	if strings.Contains(out, "\x1b") {
		t.Errorf("a control character reached the terminal: %q", out)
	}
}

func TestChecksJSONHoldsEveryPage(t *testing.T) {
	backplaneURL, _ := recordingServer(t, "/api/v1/runner-principals/site-a/checks",
		func(q url.Values) (int, string) {
			if q.Get("cursor") == "" {
				return http.StatusOK, `{"items":[` + listItemJSON + `],"next_cursor":"p2"}`
			}
			return http.StatusOK, `{"items":[` + sensorItemJSON + `],"next_cursor":null}`
		})

	var got struct {
		Items      []map[string]any `json:"items"`
		NextCursor *string          `json:"next_cursor"`
	}
	if err := json.Unmarshal([]byte(runCommand(t, newChecksCmd(), backplaneURL, "site-a", "--json")), &got); err != nil {
		t.Fatalf("checks --json is no JSON: %v", err)
	}
	if len(got.Items) != 2 || got.NextCursor != nil || got.Items[1]["name"] != "disk\x1b[2J" {
		t.Errorf("want both pages with the text as stored, got %+v", got)
	}
}

func TestChecksFailsWithNoPartialListWhenALaterPageFails(t *testing.T) {
	for name, second := range map[string]struct {
		status int
		body   string
	}{
		"server error": {http.StatusInternalServerError, `{"detail":"boom"}`},
		"same cursor":  {http.StatusOK, `{"items":[],"next_cursor":"p2"}`},
		"null":         {http.StatusOK, `null`},
		"no items":     {http.StatusOK, `{}`},
		"null items":   {http.StatusOK, `{"items":null,"next_cursor":null}`},
	} {
		t.Run(name, func(t *testing.T) {
			backplaneURL, _ := recordingServer(t, "/api/v1/runner-principals/site-a/checks",
				func(q url.Values) (int, string) {
					if q.Get("cursor") == "" {
						return http.StatusOK, `{"items":[` + listItemJSON + `],"next_cursor":"p2"}`
					}
					return second.status, second.body
				})
			stdout, stderr := failCommand(t, newChecksCmd(), "site-a", "--backplane", backplaneURL)
			if stdout != "" || stderr == "" {
				t.Errorf("want only an error, got stdout=%q stderr=%q", stdout, stderr)
			}
		})
	}
}

func TestChecksStopsWhenTheCursorsGoInACircle(t *testing.T) {
	next := map[string]string{"": "p2", "p2": "p3", "p3": "p2"}
	calls := 0
	backplaneURL, queries := recordingServer(t, "/api/v1/runner-principals/site-a/checks",
		func(q url.Values) (int, string) {
			if calls++; calls > 10 { // end the test when the command does not stop
				return http.StatusInternalServerError, `{"detail":"too many calls"}`
			}
			return http.StatusOK, `{"items":[` + listItemJSON + `],"next_cursor":"` + next[q.Get("cursor")] + `"}`
		})
	stdout, stderr := failCommand(t, newChecksCmd(), "site-a", "--backplane", backplaneURL)
	if stdout != "" || !strings.Contains(stderr, "the same page cursor twice") || len(*queries) != 3 {
		t.Errorf("after %d pages: stdout=%q stderr=%q", len(*queries), stdout, stderr)
	}
}

func TestChecksAndResultsRefuseAnAnswerWithNoItems(t *testing.T) {
	for view, newCmd := range map[string]func() *cobra.Command{"checks": newChecksCmd, "results": newResultsCmd} {
		for _, body := range []string{`null`, `{}`, `{"items":null}`, `{"items":null,"next_cursor":"p2"}`} {
			for _, extra := range [][]string{nil, {"--json"}} {
				backplaneURL, _ := recordingServer(t, "/api/v1/runner-principals/site-a/"+view,
					func(url.Values) (int, string) { return http.StatusOK, body })
				args := append([]string{"site-a", "--backplane", backplaneURL}, extra...)
				stdout, stderr := failCommand(t, newCmd(), args...)
				if stdout != "" || !strings.Contains(stderr, "has no list of items") {
					t.Errorf("%s %v on %s: stdout=%q stderr=%q", view, extra, body, stdout, stderr)
				}
			}
		}
	}
}

func TestResultsCleansTheCursorItPrints(t *testing.T) {
	backplaneURL, _ := recordingServer(t, "/api/v1/runner-principals/site-a/results",
		func(url.Values) (int, string) {
			return http.StatusOK, strings.Replace(resultsJSON, `"b2xk"`, `"b2\u001b[2Jxk"`, 1)
		})
	out := runCommand(t, newResultsCmd(), backplaneURL, "site-a")
	if strings.Contains(out, "\x1b") || !strings.Contains(out, "--cursor=b2\uFFFD[2Jxk") {
		t.Errorf("a control character of the cursor reached the terminal: %q", out)
	}
}

func TestChecksAndResultsSayWhenThereIsNothing(t *testing.T) {
	empty := func(url.Values) (int, string) { return http.StatusOK, `{"items":[],"next_cursor":null}` }
	checksURL, _ := recordingServer(t, "/api/v1/runner-principals/site-a/checks", empty)
	if out := runCommand(t, newChecksCmd(), checksURL, "site-a"); out != "this runner has no checks\n" {
		t.Errorf("checks: %q", out)
	}
	if out := runCommand(t, newChecksCmd(), checksURL, "site-a", "--json"); !strings.Contains(out, `"items": []`) {
		t.Errorf("checks --json must hold an empty list: %q", out)
	}
	resultsURL, _ := recordingServer(t, "/api/v1/runner-principals/site-a/results", empty)
	if out := runCommand(t, newResultsCmd(), resultsURL, "site-a"); out != "no stored results\n" {
		t.Errorf("results: %q", out)
	}
}

func TestResultsPrintsTheRowsAndTheNextCursor(t *testing.T) {
	backplaneURL, queries := recordingServer(t, "/api/v1/runner-principals/site-a/results",
		func(url.Values) (int, string) { return http.StatusOK, resultsJSON })

	out := runCommand(t, newResultsCmd(), backplaneURL, "site-a")

	lines := strings.Split(strings.TrimSpace(out), "\n")
	if len(lines) != 4 {
		t.Fatalf("want a header, two rows and the cursor, got:\n%s", out)
	}
	if got := strings.Join(strings.Fields(lines[1]), " "); got !=
		"2026-12-01T10:00:00Z error - nas.status ConnectError chk-1" {
		t.Errorf("first row: %q", got)
	}
	if got := strings.Fields(lines[2]); got[1] != "ok" || got[2] != "disk" || got[4] != "-" {
		t.Errorf("second row: %q", lines[2])
	}
	if lines[3] != "older results: --cursor=b2xk" {
		t.Errorf("cursor line: %q", lines[3])
	}
	if len((*queries)[0]) != 0 {
		t.Errorf("flags that are not set stay off the request: %v", (*queries)[0])
	}
}

func TestResultsSendsItsFlags(t *testing.T) {
	backplaneURL, queries := recordingServer(t, "/api/v1/runner-principals/site-a/results",
		func(url.Values) (int, string) { return http.StatusOK, resultsJSON })

	runCommand(t, newResultsCmd(), backplaneURL,
		"site-a", "--check", "chk 1&x", "--limit", "5", "--cursor", "abc=", "--json")

	q := (*queries)[0]
	if q.Get("check_ref") != "chk 1&x" || q.Get("limit") != "5" || q.Get("cursor") != "abc=" {
		t.Errorf("query: %v", q)
	}
}

func TestResultsRefusesALimitOutOfRangeBeforeTheCall(t *testing.T) {
	for _, limit := range []string{"0", "-1", "501"} {
		_, stderr := failCommand(t, newResultsCmd(), "site-a", "--limit", limit)
		if !strings.Contains(stderr, "--limit must be between 1 and 500") {
			t.Errorf("limit %s: %q", limit, stderr)
		}
	}
}

func TestChecksAndResultsShowTheRefusalOfTheServer(t *testing.T) {
	for _, tc := range []struct {
		view   string
		cmd    func() *cobra.Command
		status int
		body   string
		want   string
	}{
		{"checks", newChecksCmd, http.StatusNotFound, `{"detail":"runner_principal_not_found"}`, "runner_principal_not_found"},
		{"results", newResultsCmd, http.StatusNotFound, `{"detail":"runner_principal_not_found"}`, "runner_principal_not_found"},
		{"checks", newChecksCmd, http.StatusForbidden, `{"detail":"insufficient_role"}`, "insufficient_role"},
		{"results", newResultsCmd, http.StatusUnprocessableEntity,
			`{"detail":[{"loc":["query","cursor"],"msg":"the cursor is not valid","type":"runner_view_invalid_cursor"}]}`,
			"the cursor is not valid"},
	} {
		backplaneURL, _ := recordingServer(t, "/api/v1/runner-principals/site-a/"+tc.view,
			func(url.Values) (int, string) { return tc.status, tc.body })
		stdout, stderr := failCommand(t, tc.cmd(), "site-a", "--backplane", backplaneURL)
		if stdout != "" || !strings.Contains(stderr, tc.want) {
			t.Errorf("%s HTTP %d: stdout=%q stderr=%q", tc.view, tc.status, stdout, stderr)
		}
	}
}
