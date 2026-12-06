// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"bytes"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const exportPath = "GET /api/v1/connectors/example-rest-1.0/setup-file"

// exportFileText is a setup file as the backplane writes it. The test
// checks that the CLI keeps every byte, also the spaces and the last newline.
const exportFileText = "{\n  \"format\": \"meho-connector-setup\",\n  \"format_version\": 1\n}\n"

func exportBackplane(t *testing.T, status int, body string, query *url.Values) string {
	t.Helper()
	srv := mockBackplane(t, map[string]mockHandler{
		exportPath: func(w http.ResponseWriter, r *http.Request) {
			*query = r.URL.Query()
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(status)
			_, _ = w.Write([]byte(body))
		},
	})
	t.Cleanup(srv.Close)
	primeToken(t, srv.URL)
	return srv.URL
}

func TestRunExportWritesTheFileToStdoutByteForByte(t *testing.T) {
	var query url.Values
	backplane := exportBackplane(t, 200, exportFileText, &query)
	cmd, out, _ := newConfirmGroupTestCmd()

	err := runExport(cmd, exportOptions{ConnectorID: "example-rest-1.0", BackplaneOverride: backplane})
	if err != nil {
		t.Fatalf("runExport: %v", err)
	}
	if !bytes.Equal(out.Bytes(), []byte(exportFileText)) {
		t.Fatalf("stdout = %q, want %q", out.String(), exportFileText)
	}
	if len(query) != 0 {
		t.Fatalf("query sent: %v", query)
	}
}

func TestRunExportWritesTheFileAndSendsPrefer(t *testing.T) {
	var query url.Values
	backplane := exportBackplane(t, 200, exportFileText, &query)
	cmd, out, errBuf := newConfirmGroupTestCmd()
	target := filepath.Join(t.TempDir(), "setup.json")

	err := runExport(cmd, exportOptions{
		ConnectorID: "example-rest-1.0", OutFile: target, Prefer: "tenant", BackplaneOverride: backplane,
	})
	if err != nil {
		t.Fatalf("runExport: %v", err)
	}
	got, err := os.ReadFile(target)
	if err != nil {
		t.Fatalf("read: %v", err)
	}
	if string(got) != exportFileText {
		t.Fatalf("file = %q", got)
	}
	if out.Len() != 0 {
		t.Fatalf("stdout should be empty, got %q", out.String())
	}
	if !strings.Contains(errBuf.String(), target) {
		t.Fatalf("stderr does not name the file: %q", errBuf.String())
	}
	if query.Get("prefer") != "tenant" {
		t.Fatalf("prefer = %q", query.Get("prefer"))
	}
}

func TestRunExportShowsTheRefusal(t *testing.T) {
	var query url.Values
	body := `{"detail":"connector 'example-rest-1.0' has no imported operations, so it has no setup file."}`
	backplane := exportBackplane(t, 404, body, &query)
	cmd, out, errBuf := newConfirmGroupTestCmd()

	err := runExport(cmd, exportOptions{ConnectorID: "example-rest-1.0", BackplaneOverride: backplane})
	if err == nil {
		t.Fatal("want an error for a 404")
	}
	if out.Len() != 0 {
		t.Fatalf("stdout should be empty, got %q", out.String())
	}
	if !strings.Contains(errBuf.String(), "no imported operations") {
		t.Fatalf("stderr = %q", errBuf.String())
	}
}

func TestRunExportRefusesAnUnknownPrefer(t *testing.T) {
	cmd, _, _ := newConfirmGroupTestCmd()
	if err := runExport(cmd, exportOptions{ConnectorID: "example-rest-1.0", Prefer: "other"}); err == nil {
		t.Fatal("want an error for --prefer other")
	}
}
