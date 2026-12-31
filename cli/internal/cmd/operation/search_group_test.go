// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package operation

import (
	"bytes"
	"context"
	"strings"
	"testing"

	"github.com/evoila/meho/cli/internal/api"
)

// TestSearchGroupWithoutQueryListsTheGroup — --group alone sends no
// `q`, and the output says how many operations were left out.
func TestSearchGroupWithoutQueryListsTheGroup(t *testing.T) {
	f := &fakeOperationsClient{
		searchResponses: []*api.GetSearchApiV1OperationsSearchGetResponse{
			{HTTPResponse: makeHTTPResp(200), Body: []byte(`{"hits":[
				{"op_id":"vault.kv.list","summary":"List.","description":null,"group_key":"kv",
				 "safety_level":"safe","requires_approval":false}
			],"query_duration_ms":1,"outcome":"listed","operations_more":3}`)},
		},
	}
	opts := searchOptions{ConnectorID: "vault-1.x", GroupKey: "kv", Limit: 1}
	got, err := getSearch(context.Background(), f, opts)
	if err != nil {
		t.Fatalf("getSearch: %v", err)
	}
	sent := f.lastSearchParams
	if sent.Q != nil {
		t.Errorf("q should be left out; got %q", *sent.Q)
	}
	if sent.Group == nil || *sent.Group != "kv" {
		t.Errorf("group should be kv; got %v", sent.Group)
	}
	var out bytes.Buffer
	printGroupListing(&out, opts, got)
	for _, want := range []string{"vault.kv.list", "1 operation(s)", "3 more not shown"} {
		if !strings.Contains(out.String(), want) {
			t.Errorf("output should contain %q; got %s", want, out.String())
		}
	}
}

// TestSearchWithoutAnyInputNamesTheChoices — no query, no --group and
// no --op-id is refused before any request, and the text names the flags.
func TestSearchWithoutAnyInputNamesTheChoices(t *testing.T) {
	cmd := newSearchCmd()
	var stderr bytes.Buffer
	cmd.SetErr(&stderr)
	cmd.SetArgs([]string{"vault-1.x"})
	if err := cmd.Execute(); err == nil {
		t.Fatal("expected an error")
	}
	if !strings.Contains(stderr.String(), "unless --group or --op-id is set") {
		t.Errorf("error should name the flags; got %s", stderr.String())
	}
}

// TestSearchBlankGroupIsRefusedLocally — a --group of only spaces counts
// as not given, so nothing is sent.
func TestSearchBlankGroupIsRefusedLocally(t *testing.T) {
	for _, args := range [][]string{
		{"vault-1.x", "--group", "  "},
		{"vault-1.x", " ", "--group", "\t"},
	} {
		f := &fakeOperationsClient{}
		withFakeClient(t, f)
		cmd := newSearchCmd()
		var stderr bytes.Buffer
		cmd.SetErr(&stderr)
		cmd.SetArgs(append(args, "--backplane", "https://x"))
		if err := cmd.Execute(); err == nil {
			t.Fatalf("%q: expected an error", args)
		}
		if !strings.Contains(stderr.String(), "unless --group or --op-id is set") {
			t.Errorf("%q: error should name the flags; got %s", args, stderr.String())
		}
		if f.lastSearchParams != nil {
			t.Errorf("%q: no request should be sent", args)
		}
	}
}

// TestSearchBlankQueryWithGroupPrintsTheListing — a blank query with
// --group lists the group and still says how many were left out. At the
// highest --limit the text does not say to raise it.
func TestSearchBlankQueryWithGroupPrintsTheListing(t *testing.T) {
	for limit, want := range map[string]string{
		"1":  "3 more not shown: raise --limit (at most 50) or add a query",
		"50": "3 more not shown: add a query",
	} {
		f := &fakeOperationsClient{
			searchResponses: []*api.GetSearchApiV1OperationsSearchGetResponse{
				{HTTPResponse: makeHTTPResp(200), Body: []byte(`{"hits":[
					{"op_id":"vault.kv.list","summary":"List.","description":null,"group_key":"kv",
					 "safety_level":"safe","requires_approval":false}
				],"query_duration_ms":1,"outcome":"listed","operations_more":3}`)},
			},
		}
		withFakeClient(t, f)
		cmd := newSearchCmd()
		var out bytes.Buffer
		cmd.SetOut(&out)
		cmd.SetArgs([]string{"vault-1.x", "  ", "--group", " kv ", "--limit", limit, "--backplane", "https://x"})
		if err := cmd.Execute(); err != nil {
			t.Fatalf("limit %s: %v", limit, err)
		}
		sent := f.lastSearchParams
		if sent.Q != nil || sent.Group == nil || *sent.Group != "kv" {
			t.Errorf("limit %s: want group kv and no q; got q=%v group=%v", limit, sent.Q, sent.Group)
		}
		if !strings.Contains(out.String(), want+"\n") {
			t.Errorf("limit %s: output should contain %q; got %s", limit, want, out.String())
		}
	}
}
