// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"encoding/json"
	"net/http"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/evoila/meho/cli/internal/api"
)

const groupsPath = "GET /api/v1/connectors/imported-groups"

func groupsFixture() api.ImportedGroupsResponse {
	who := "person-1"
	at := time.Date(2026, 11, 29, 10, 0, 0, 0, time.UTC)
	return api.ImportedGroupsResponse{
		Items: []api.ImportedGroupRow{
			{
				ConnectorId: "example-rest-1.0", Scope: api.ImportedGroupRowScopeTenant,
				GroupKey: "items", Name: "Items", ReviewStatus: "enabled",
				AttributesConfirmedBy: &who, AttributesConfirmedAt: &at,
				ImportedOpCount: 3, EnabledOpCount: 2, UndeclaredOpCount: 1,
			},
			{
				ConnectorId: "example-rest-1.0", Scope: api.ImportedGroupRowScopeTenant,
				GroupKey: "users", Name: "Users", ReviewStatus: "staged",
				ImportedOpCount: 4, UndeclaredOpCount: 4,
			},
		},
		Connectors: []api.ImportedConnectorRow{
			{ConnectorId: "example-rest-1.0", Scope: api.ImportedConnectorRowScopeTenant, UngroupedImportedOpCount: 2},
		},
	}
}

// groupsBackplane answers 200 with groupsFixture and keeps the query it got.
func groupsBackplane(t *testing.T, query *url.Values) string {
	t.Helper()
	srv := mockBackplane(t, map[string]mockHandler{
		groupsPath: func(w http.ResponseWriter, r *http.Request) {
			*query = r.URL.Query()
			writeJSON(t, w, 200, groupsFixture())
		},
	})
	t.Cleanup(srv.Close)
	primeToken(t, srv.URL)
	return srv.URL
}

func TestRunGroupsPrintsTheTable(t *testing.T) {
	var query url.Values
	backplane := groupsBackplane(t, &query)
	cmd, out, _ := newConfirmGroupTestCmd()

	if err := runGroups(cmd, groupsOptions{BackplaneOverride: backplane}); err != nil {
		t.Fatalf("runGroups: %v", err)
	}
	if len(query) != 0 {
		t.Fatalf("query sent: %v", query)
	}
	text := out.String()
	for _, want := range []string{
		"2 group(s) with imported operations",
		"UNDECLARED",
		"person-1 2026-11-29",
		"items",
		"users",
		"example-rest-1.0 (tenant): 2 imported operation(s) in no group",
	} {
		if !strings.Contains(text, want) {
			t.Fatalf("output has no %q:\n%s", want, text)
		}
	}
	usersLine := ""
	for _, line := range strings.Split(text, "\n") {
		if strings.Contains(line, " users ") {
			usersLine = line
		}
	}
	if !strings.Contains(usersLine, " no ") || !strings.HasSuffix(strings.TrimSpace(usersLine), "4") {
		t.Fatalf("users row: %q", usersLine)
	}
}

func TestRunGroupsPrintsJSONAndSendsTheFilters(t *testing.T) {
	var query url.Values
	backplane := groupsBackplane(t, &query)
	cmd, out, _ := newConfirmGroupTestCmd()

	err := runGroups(cmd, groupsOptions{
		ConnectorID: "example-rest-1.0", Unconfirmed: true, JSONOut: true, BackplaneOverride: backplane,
	})
	if err != nil {
		t.Fatalf("runGroups: %v", err)
	}
	if query.Get("connector_id") != "example-rest-1.0" || query.Get("unconfirmed") != "true" {
		t.Fatalf("query sent: %v", query)
	}
	var got api.ImportedGroupsResponse
	if err := json.Unmarshal(out.Bytes(), &got); err != nil {
		t.Fatalf("decode JSON output %q: %v", out.String(), err)
	}
	if len(got.Items) != 2 || got.Items[0].UndeclaredOpCount != 1 || got.Connectors[0].UngroupedImportedOpCount != 2 {
		t.Fatalf("JSON output: %+v", got)
	}
}

func TestRunGroupsShowsARefusal(t *testing.T) {
	srv := mockBackplane(t, map[string]mockHandler{
		groupsPath: func(w http.ResponseWriter, _ *http.Request) {
			writeJSON(t, w, 403, map[string]string{"detail": "operator role required"})
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)
	cmd, _, _ := newConfirmGroupTestCmd()

	if err := runGroups(cmd, groupsOptions{BackplaneOverride: srv.URL}); err == nil {
		t.Fatal("expected an error for a 403")
	}
}
