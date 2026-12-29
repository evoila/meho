// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package operation

import (
	"bytes"
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/output"
)

// TestGetGroupsSendsGroupAndCursor — --group and --cursor reach the query.
func TestGetGroupsSendsGroupAndCursor(t *testing.T) {
	body, _ := json.Marshal(GroupsResponse{ConnectorID: "vault-1.x"})
	f := &fakeOperationsClient{
		groupsResponses: []*api.GetGroupsApiV1OperationsGroupsGetResponse{
			{HTTPResponse: makeHTTPResp(200), Body: body},
			{HTTPResponse: makeHTTPResp(200), Body: body},
		},
	}
	query := groupsQuery{group: "kv", cursor: "auth"}
	if _, err := getGroups(context.Background(), f, "vault-1.x", query); err != nil {
		t.Fatalf("getGroups: %v", err)
	}
	p := f.lastGroupsParams
	if p.Group == nil || *p.Group != "kv" || p.Cursor == nil || *p.Cursor != "auth" {
		t.Fatalf("group and cursor not sent: %+v", p)
	}
	if _, err := getGroups(context.Background(), f, "vault-1.x", groupsQuery{}); err != nil {
		t.Fatalf("getGroups: %v", err)
	}
	if f.lastGroupsParams.Group != nil || f.lastGroupsParams.Cursor != nil {
		t.Fatalf("without the flags nothing should be sent: %+v", f.lastGroupsParams)
	}
}

// TestGroupOperationsArePrinted — the table shows each operation line, the
// count left out, the next page and the note.
func TestGroupOperationsArePrinted(t *testing.T) {
	raw := `{"connector_id": "vault-1.x", "next_cursor": "kv", "note": "no group",
		"groups": [{"group_key": "kv", "name": "KV", "when_to_use": "Secrets.",
		"operation_count": 3, "operations_more": 1, "operations": [
		{"op_id": "vault.kv.read", "summary": "Read a secret.", "safety_level": "safe", "requires_approval": false},
		{"op_id": "vault.kv.delete", "summary": null, "safety_level": "destructive", "requires_approval": true}]}]}`
	var answer GroupsResponse
	if err := json.Unmarshal([]byte(raw), &answer); err != nil {
		t.Fatalf("decode: %v", err)
	}
	var buf bytes.Buffer
	printGroupsTable(&buf, &answer)
	out := buf.String()
	for _, want := range []string{
		"vault.kv.read (safe) Read a secret.",
		"vault.kv.delete (destructive, needs approval)",
		"… 1 more: use meho operation search with --group kv",
		"more groups: run again with --cursor kv",
		"note: no group",
	} {
		if !strings.Contains(out, want) {
			t.Fatalf("output misses %q:\n%s", want, out)
		}
	}
}

// TestGroupsWithoutOperationsPrintAsBefore — an answer without operation
// lines (the switch off) prints no extra line.
func TestGroupsWithoutOperationsPrintAsBefore(t *testing.T) {
	answer := GroupsResponse{
		ConnectorID: "vault-1.x",
		Groups:      []GroupSummary{{GroupKey: "kv", Name: "KV", WhenToUse: "Secrets.", OperationCount: 3}},
	}
	var buf bytes.Buffer
	printGroupsTable(&buf, &answer)
	lines := strings.Split(strings.TrimSpace(buf.String()), "\n")
	if len(lines) != 3 {
		t.Fatalf("want header, column line and one group row; got:\n%s", buf.String())
	}
}

// TestGroupsJSONKeepsTheOperationsField — --json prints the operation
// fields as the backplane sent them: with the switch on, a group without
// typed operations keeps `"operations": []`; with the switch off there is
// no operations field at all.
func TestGroupsJSONKeepsTheOperationsField(t *testing.T) {
	cases := []struct {
		name string
		raw  string
		want []string
		not  []string
	}{
		{
			name: "switch on",
			raw: `{"connector_id": "vault-1.x", "next_cursor": null, "groups": [
				{"group_key": "raw", "name": "Raw", "when_to_use": "Raw.", "operation_count": 4, "operations": []},
				{"group_key": "kv", "name": "KV", "when_to_use": "Secrets.", "operation_count": 3,
				 "operations_more": 2, "operations": [
				 {"op_id": "vault.kv.read", "summary": null, "safety_level": "safe", "requires_approval": false}]}]}`,
			want: []string{`"operations": []`, `"op_id": "vault.kv.read"`, `"summary": null`, `"operations_more": 2`},
		},
		{
			name: "switch off",
			raw: `{"connector_id": "vault-1.x", "next_cursor": null, "groups": [
				{"group_key": "kv", "name": "KV", "when_to_use": "Secrets.", "operation_count": 3}]}`,
			not: []string{`"operations"`, `"operations_more"`},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			f := &fakeOperationsClient{
				groupsResponses: []*api.GetGroupsApiV1OperationsGroupsGetResponse{
					{HTTPResponse: makeHTTPResp(200), Body: []byte(tc.raw)},
				},
			}
			answer, err := getGroups(context.Background(), f, "vault-1.x", groupsQuery{})
			if err != nil {
				t.Fatalf("getGroups: %v", err)
			}
			var buf bytes.Buffer
			if err := output.PrintJSON(&buf, answer); err != nil {
				t.Fatalf("PrintJSON: %v", err)
			}
			out := buf.String()
			for _, want := range tc.want {
				if !strings.Contains(out, want) {
					t.Fatalf("JSON misses %s:\n%s", want, out)
				}
			}
			for _, not := range tc.not {
				if strings.Contains(out, not) {
					t.Fatalf("JSON should not have %s:\n%s", not, out)
				}
			}
		})
	}
}

// TestAgentGuideIsPrintedAndKeptInJSON — the table names each guide, and
// --json keeps the text, a null text and a read error.
func TestAgentGuideIsPrintedAndKeptInJSON(t *testing.T) {
	const start = `{"connector_id":"k8s-1.x","groups":[],"next_cursor":null,"agent_guide":`
	guides := `{"uri":"meho://connectors/k8s-1.x/guide","guides":[` +
		`{"id":"k8s.a","title":"Scale","when_to_use":"First.","applies_to":[{"connector":"k8s","versions":"*"}],"body":"Read."},` +
		`{"id":"k8s.b","title":"Long","when_to_use":"Later.","applies_to":[{"connector":"k8s","versions":"*"}],"body":null}],"guides_more":2}`
	failed := `{"uri":"meho://connectors/k8s-1.x/guide","error":"could not read"}`
	for raw, wants := range map[string][]string{
		start + guides + "}": {"guide: Scale — First.", "guide: Long — Later.", "guides not shown: 2"},
		start + failed + "}": {"note: could not read"},
	} {
		var answer GroupsResponse
		if err := json.Unmarshal([]byte(raw), &answer); err != nil {
			t.Fatalf("decode: %v", err)
		}
		var buf bytes.Buffer
		printGroupsTable(&buf, &answer)
		for _, want := range wants {
			if !strings.Contains(buf.String(), want) {
				t.Fatalf("output misses %q:\n%s", want, buf.String())
			}
		}
		again, err := json.Marshal(answer)
		if err != nil {
			t.Fatalf("encode: %v", err)
		}
		if string(again) != raw {
			t.Fatalf("--json changed the answer:\n got %s\nwant %s", again, raw)
		}
	}
}
