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

// fullUserID is a user id of full length (36 characters).
const fullUserID = "5f0c1d2e-3a4b-4c5d-8e6f-7a8b9c0d1e2f"

// groupsRouteText is the answer text the route sends for a confirmed
// group: the time is UTC with its offset.
const groupsRouteText = `{"items":[{"connector_id":"example-rest-2026-04","product":"example","scope":"tenant",` +
	`"group_key":"items","name":"Items","review_status":"enabled",` +
	`"attributes_confirmed_by":"` + fullUserID + `",` +
	`"attributes_confirmed_at":"2026-11-29T10:00:00Z",` +
	`"imported_op_count":3,"enabled_op_count":2,"undeclared_op_count":0}],` +
	`"connectors":[{"connector_id":"example-rest-2026-04","product":"example","scope":"tenant","ungrouped_imported_op_count":0}]}`

func groupsFixture() api.ImportedGroupsResponse {
	who := fullUserID
	at := time.Date(2026, 11, 29, 10, 0, 0, 0, time.UTC)
	return api.ImportedGroupsResponse{
		Items: []api.ImportedGroupRow{
			{
				ConnectorId: "example-rest-1.0", Product: "example-product-current-name", Scope: api.ImportedGroupRowScopeTenant,
				GroupKey: "items", Name: "Items", ReviewStatus: "enabled",
				AttributesConfirmedBy: &who, AttributesConfirmedAt: &at,
				ImportedOpCount: 3, EnabledOpCount: 2, UndeclaredOpCount: 1,
			},
			{
				ConnectorId: "example-rest-1.0", Product: "example-product-former-name", Scope: api.ImportedGroupRowScopeTenant,
				GroupKey: "users", Name: "Users", ReviewStatus: "staged",
				ImportedOpCount: 4, UndeclaredOpCount: 4,
			},
		},
		Connectors: []api.ImportedConnectorRow{
			{ConnectorId: "example-rest-1.0", Product: "example", Scope: api.ImportedConnectorRowScopeTenant, UngroupedImportedOpCount: 2, UngroupedUndeclaredOpCount: 1},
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
		"EMPTY FACTS",
		"CONFIRMED BY",
		"items",
		"users",
		"example-rest-1.0 (tenant, product example): 2 imported operation(s) in no group, 1 with empty facts",
	} {
		if !strings.Contains(text, want) {
			t.Fatalf("output has no %q:\n%s", want, text)
		}
	}
	headerLine, itemsLine, usersLine := "", "", ""
	for _, line := range strings.Split(text, "\n") {
		if strings.HasPrefix(line, "CONNECTOR ") {
			headerLine = line
		}
		if strings.Contains(line, " items ") {
			itemsLine = line
		}
		if strings.Contains(line, " users ") {
			usersLine = line
		}
	}
	if !strings.Contains(itemsLine, " "+fullUserID+" 2026-11-29 ") {
		t.Fatalf("items row has no full confirmer and date: %q", itemsLine)
	}
	if !strings.HasSuffix(strings.TrimSpace(headerLine), " EMPTY FACTS PRODUCT") {
		t.Fatalf("header has no PRODUCT as its last column: %q", headerLine)
	}
	if !strings.HasSuffix(itemsLine, " 1 example-product-current-name") {
		t.Fatalf("items row has no full product name last: %q", itemsLine)
	}
	if !strings.Contains(usersLine, " no ") || !strings.HasSuffix(usersLine, " 4 example-product-former-name") {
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

// routeTextBackplane answers 200 with the exact text the route sends.
func routeTextBackplane(t *testing.T) string {
	t.Helper()
	srv := mockBackplane(t, map[string]mockHandler{
		groupsPath: func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(groupsRouteText))
		},
	})
	t.Cleanup(srv.Close)
	primeToken(t, srv.URL)
	return srv.URL
}

func TestRunGroupsReadsTheRouteTimeInTheTable(t *testing.T) {
	backplane := routeTextBackplane(t)
	cmd, out, _ := newConfirmGroupTestCmd()

	if err := runGroups(cmd, groupsOptions{BackplaneOverride: backplane}); err != nil {
		t.Fatalf("runGroups: %v", err)
	}
	if !strings.Contains(out.String(), " "+fullUserID+" 2026-11-29 ") {
		t.Fatalf("table has no confirmer and date:\n%s", out.String())
	}
}

func TestRunGroupsReadsTheRouteTimeInJSON(t *testing.T) {
	backplane := routeTextBackplane(t)
	cmd, out, _ := newConfirmGroupTestCmd()

	if err := runGroups(cmd, groupsOptions{JSONOut: true, BackplaneOverride: backplane}); err != nil {
		t.Fatalf("runGroups: %v", err)
	}
	var got api.ImportedGroupsResponse
	if err := json.Unmarshal(out.Bytes(), &got); err != nil {
		t.Fatalf("decode JSON output %q: %v", out.String(), err)
	}
	want := time.Date(2026, 11, 29, 10, 0, 0, 0, time.UTC)
	if len(got.Items) != 1 || got.Items[0].AttributesConfirmedAt == nil ||
		!got.Items[0].AttributesConfirmedAt.Equal(want) {
		t.Fatalf("JSON output: %+v", got)
	}
}
