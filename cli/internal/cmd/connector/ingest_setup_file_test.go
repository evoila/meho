// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/evoila/meho/cli/internal/api"
)

func setupFileOptions(t *testing.T, content []byte) ingestOptions {
	t.Helper()
	path := filepath.Join(t.TempDir(), "example.meho-setup.json")
	if err := os.WriteFile(path, content, 0o600); err != nil {
		t.Fatal(err)
	}
	return ingestOptions{
		Product: "example", Version: "1.0", ImplID: "example-rest",
		Specs: []string{"https://specs.example.test/api.yaml"}, SetupFile: path,
	}
}

func TestSetupFileIsSentAsItIs(t *testing.T) {
	const text = "{\n  \"format\": \"meho-connector-setup\"\n}\n"
	body, err := buildIngestRequest(setupFileOptions(t, []byte(text)))
	if err != nil {
		t.Fatal(err)
	}
	if body.SetupFile == nil || *body.SetupFile != text {
		t.Fatalf("setup_file = %v, want the bytes of the file", body.SetupFile)
	}
}

func TestSetupFileIsLeftOutOfTheRequestWhenNotGiven(t *testing.T) {
	opts := setupFileOptions(t, []byte("{}"))
	opts.SetupFile = ""
	body, err := buildIngestRequest(opts)
	if err != nil {
		t.Fatal(err)
	}
	sent, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(sent), "setup_file") {
		t.Fatalf("request holds setup_file: %s", sent)
	}
}

func TestSetupFileThatCannotBeSentIsRefused(t *testing.T) {
	missing := setupFileOptions(t, []byte("{}"))
	missing.SetupFile += ".missing"
	for name, opts := range map[string]ingestOptions{
		"missing":   missing,
		"empty":     setupFileOptions(t, nil),
		"not UTF-8": setupFileOptions(t, []byte{0xff, 0xfe, 0x00}),
	} {
		if _, err := buildIngestRequest(opts); err == nil || !strings.Contains(err.Error(), "--setup-file") {
			t.Errorf("%s: err = %v, want a refusal that names --setup-file", name, err)
		}
	}
}

func TestIngestSummarySaysWhatTheSetupFileDid(t *testing.T) {
	scheme := "basic"
	var b bytes.Buffer
	printIngestSummary(&b, ingestOptions{}, &api.IngestResponse{Ingestion: api.IngestionResultModel{
		ConnectorId: "example-rest-1.0",
		SetupFile: &api.SetupFileOutcome{
			GroupsCreated: 2, ProposalsStored: 5, AuthSchemeAtSource: &scheme,
			WithoutProposal:       []api.SetupFileSkippedOp{{Operation: "GET /items", Reason: "it differs"}},
			RaisedOps:             []api.SetupFileRaisedOp{{OpId: "POST:/items", SafetyLevel: "dangerous"}},
			ApprovalOffNotApplied: []string{"DELETE /items/{id}"},
		},
	}})
	for _, want := range []string{
		"2 groups, 5 proposals to confirm, every operation is off",
		"basic (not applied",
		"no proposal: GET /items: it differs",
		"POST:/items is dangerous",
		"not applied here: DELETE /items/{id}",
	} {
		if !strings.Contains(b.String(), want) {
			t.Errorf("summary misses %q:\n%s", want, b.String())
		}
	}
	if strings.Contains(b.String(), "grouping: skipped") {
		t.Errorf("summary says the grouping was skipped:\n%s", b.String())
	}
}
