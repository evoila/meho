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
