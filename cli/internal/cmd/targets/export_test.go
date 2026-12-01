// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package targets

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/spf13/cobra"
	"gopkg.in/yaml.v3"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/output"
)

const tenantA = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

// settingsExport is what GET /api/v1/settings/export sends: PyYAML's
// quoting, the key order of TARGET_KEYS, and a target with no version.
const settingsExport = `apiVersion: meho.evoila.com/v1
kind: Settings
metadata:
  exportedAt: '2026-11-06T12:00:00Z'
spec:
  tenants:
  - id: ` + tenantA + `
    policies:
      announce_gate_enabled: false
    conventions: []
    targets:
    - name: vc-01
      product: vsphere
      version: '8.0'
      host: vc-01-old.example.test
      port: null
      fqdn: null
      aliases: []
      auth_model: shared_service_account
      secret_field_map: {}
      verify_tls: true
      tls_ca_pin: null
      tls_server_name: null
      vpn_required: false
      preferred_impl_id: null
      flight_recorder_capture: null
      notes: null
      extras:
        sso_realm: corp
    - name: bare
      product: vsphere
      version: null
      host: bare.example.test
      secret_ref: null
      extras: {}
`

const twoTenants = `apiVersion: meho.evoila.com/v1
kind: Settings
spec:
  tenants:
  - id: ` + tenantA + `
    targets: []
  - id: bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb
    targets: []
`

func exportServer(t *testing.T, body string, seenTenant *string) *httptest.Server {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/v1/settings/export", func(w http.ResponseWriter, r *http.Request) {
		if seenTenant != nil {
			*seenTenant = r.URL.Query().Get("tenant_id")
		}
		_, _ = io.WriteString(w, body)
	})
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	return srv
}

func runExport(t *testing.T, args ...string) (string, string, error) {
	t.Helper()
	cmd := NewRootCmd()
	var stdout, stderr bytes.Buffer
	cmd.SetOut(&stdout)
	cmd.SetErr(&stderr)
	cmd.SetArgs(append([]string{"export"}, args...))
	err := cmd.Execute()
	return stdout.String(), stderr.String(), err
}

func decodeYAML(t *testing.T, text string) map[string]any {
	t.Helper()
	var out map[string]any
	if err := yaml.Unmarshal([]byte(text), &out); err != nil {
		t.Fatal(err)
	}
	return out
}

func TestExportEntriesEqualTheSettingsFile(t *testing.T) {
	srv := exportServer(t, settingsExport, nil)
	seedXDGAndToken(t, srv.URL)
	stdout, _, err := runExport(t)
	if err != nil {
		t.Fatal(err)
	}
	spec := decodeYAML(t, settingsExport)["spec"].(map[string]any)
	want := spec["tenants"].([]any)[0].(map[string]any)["targets"]
	if got := decodeYAML(t, stdout)["targets"]; !reflect.DeepEqual(got, want) {
		t.Errorf("entries:\n%v\nwant:\n%v", got, want)
	}
	// Key order and quoting survive: `version: 8.0` would read back as a number.
	if !strings.Contains(stdout, `version: "8.0"`) && !strings.Contains(stdout, `version: '8.0'`) {
		t.Errorf("version is not quoted:\n%s", stdout)
	}
	if strings.Index(stdout, "name: vc-01") > strings.Index(stdout, "product: vsphere") {
		t.Errorf("key order changed:\n%s", stdout)
	}
	if strings.Contains(stdout, "spec:") || strings.Contains(stdout, "policies") {
		t.Errorf("more than the targets:\n%s", stdout)
	}
}

// The round-trip acceptance criterion: an export reads back through
// `meho targets import`, `version` stays a column, and `extras: {}` and
// `version: null` do not break it (#3649).
func TestExportThenImportRoundTrips(t *testing.T) {
	srv := exportServer(t, settingsExport, nil)
	seedXDGAndToken(t, srv.URL)
	stdout, _, err := runExport(t)
	if err != nil {
		t.Fatal(err)
	}

	entries, err := parseTargetsYAML([]byte(stdout))
	if err != nil {
		t.Fatalf("parseTargetsYAML: %v", err)
	}
	created, warnings := entryToCreateBody(entries[0])
	if len(warnings) != 0 {
		t.Errorf("warnings: %v", warnings)
	}
	if created["version"] != "8.0" {
		t.Errorf("version = %v", created["version"])
	}
	if extras := created["extras"].(map[string]any); extras["sso_realm"] != "corp" || len(extras) != 1 {
		t.Errorf("extras = %v", extras)
	}

	bare, _ := entryToUpdateBody(entries[1])
	if extras, ok := bare["extras"].(map[string]any); !ok || len(extras) != 0 {
		t.Errorf("an explicit empty extras must reach the PATCH: %v", bare)
	}
	if v, ok := bare["version"]; !ok || v != nil {
		t.Errorf("version: null must reach the PATCH: %v", bare)
	}
	if v, ok := bare["secret_ref"]; !ok || v != nil {
		t.Errorf("secret_ref: null must stay explicit: %v", bare)
	}

	raw, err := json.Marshal(created)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), `"version":"8.0"`) {
		t.Errorf("body: %s", raw)
	}
}

func TestExportWritesOutFile(t *testing.T) {
	srv := exportServer(t, settingsExport, nil)
	seedXDGAndToken(t, srv.URL)
	path := filepath.Join(t.TempDir(), "targets.yaml")
	stdout, _, err := runExport(t, "--out", path)
	if err != nil {
		t.Fatal(err)
	}
	if stdout != "" {
		t.Errorf("stdout = %q", stdout)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := parseTargetsYAML(data); err != nil {
		t.Errorf("parse: %v", err)
	}
}

func TestExportOfSeveralTenantsAsksForOne(t *testing.T) {
	var seen string
	srv := exportServer(t, twoTenants, &seen)
	seedXDGAndToken(t, srv.URL)
	_, stderr, err := runExport(t)
	var coder output.ExitCoder
	if !errors.As(err, &coder) || coder.ExitCode() != output.ExitUsage {
		t.Fatalf("err = %v", err)
	}
	if !strings.Contains(stderr, "--tenant") || !strings.Contains(stderr, tenantA) {
		t.Errorf("stderr: %s", stderr)
	}

	srv2 := exportServer(t, settingsExport, &seen)
	seedXDGAndToken(t, srv2.URL)
	if _, _, err := runExport(t, "--tenant", tenantA); err != nil {
		t.Fatal(err)
	}
	if seen != tenantA {
		t.Errorf("tenant_id = %q", seen)
	}
}

func TestExportRefusesATenantThatIsNoUUID(t *testing.T) {
	srv := exportServer(t, settingsExport, nil)
	seedXDGAndToken(t, srv.URL)
	_, stderr, err := runExport(t, "--tenant", "acme")
	var coder output.ExitCoder
	if !errors.As(err, &coder) || coder.ExitCode() != output.ExitUsage {
		t.Fatalf("err = %v, stderr %s", err, stderr)
	}
}

func TestNewRootCmdListsExport(t *testing.T) {
	var found *cobra.Command
	for _, sub := range NewRootCmd().Commands() {
		if sub.Name() == "export" {
			found = sub
		}
	}
	if found == nil {
		t.Fatal("no export verb")
	}
}

// An explicit --tenant goes into the Meho-Tenant header too, so the
// header and tenant_id name the same tenant, also over a saved choice.
func TestExportSendsAnExplicitTenantInTheHeader(t *testing.T) {
	var seenQuery, seenHeader string
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/v1/settings/export", func(w http.ResponseWriter, r *http.Request) {
		seenQuery, seenHeader = r.URL.Query().Get("tenant_id"), r.Header.Get("Meho-Tenant")
		_, _ = io.WriteString(w, settingsExport)
	})
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	seedXDGAndToken(t, srv.URL)

	cmd := NewRootCmd()
	ctx := api.WithTenant(context.Background(), "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
	cmd.SetOut(io.Discard)
	cmd.SetErr(io.Discard)
	cmd.SetArgs([]string{"export", "--tenant", tenantA})
	if err := cmd.ExecuteContext(ctx); err != nil {
		t.Fatal(err)
	}
	if seenQuery != tenantA || seenHeader != tenantA {
		t.Errorf("tenant_id %q, Meho-Tenant %q; want both %q", seenQuery, seenHeader, tenantA)
	}
}

// The export replaces an existing file as a whole. The new file is the
// owner's only, also when the old one could be read by others.
func TestExportReplacesAReadableFileWithAPrivateOne(t *testing.T) {
	srv := exportServer(t, settingsExport, nil)
	seedXDGAndToken(t, srv.URL)
	path := filepath.Join(t.TempDir(), "targets.yaml")
	if err := os.WriteFile(path, []byte("old"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, 0o644); err != nil {
		t.Fatal(err)
	}
	if _, _, err := runExport(t, "--out", path); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if mode := info.Mode().Perm(); mode != 0o600 {
		t.Errorf("mode = %o, want 600", mode)
	}
	data, _ := os.ReadFile(path)
	if !strings.Contains(string(data), "vc-01") {
		t.Errorf("file not written: %q", data)
	}
	leftovers, _ := filepath.Glob(filepath.Join(filepath.Dir(path), ".targets.yaml.*"))
	if len(leftovers) != 0 {
		t.Errorf("temporary files left: %v", leftovers)
	}
}

// A tenant with no targets exports `targets: []`. Importing that file
// again succeeds and writes nothing.
func TestExportOfAnEmptyTenantImportsAgain(t *testing.T) {
	writes := 0
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/v1/settings/export", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = io.WriteString(w, "apiVersion: meho.evoila.com/v1\nkind: Settings\nspec:\n  tenants:\n  - id: "+
			tenantA+"\n    targets: []\n")
	})
	mux.HandleFunc("GET /api/v1/targets", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"items":[],"next_cursor":null}`)
	})
	mux.HandleFunc("/api/v1/targets/", func(w http.ResponseWriter, _ *http.Request) {
		writes++
		w.WriteHeader(http.StatusInternalServerError)
	})
	mux.HandleFunc("POST /api/v1/targets", func(w http.ResponseWriter, _ *http.Request) {
		writes++
		w.WriteHeader(http.StatusInternalServerError)
	})
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	seedXDGAndToken(t, srv.URL)

	path := filepath.Join(t.TempDir(), "targets.yaml")
	if _, _, err := runExport(t, "--out", path); err != nil {
		t.Fatal(err)
	}
	data, _ := os.ReadFile(path)
	if strings.TrimSpace(string(data)) != "targets: []" {
		t.Fatalf("export = %q", data)
	}

	cmd := NewRootCmd()
	var stdout bytes.Buffer
	cmd.SetOut(&stdout)
	cmd.SetErr(io.Discard)
	cmd.SetArgs([]string{"import", path})
	if err := cmd.Execute(); err != nil {
		t.Fatalf("import: %v", err)
	}
	if writes != 0 {
		t.Errorf("writes = %d, want 0", writes)
	}
	if !strings.Contains(stdout.String(), "0 created, 0 updated") {
		t.Errorf("stdout = %q", stdout.String())
	}
}

// PyYAML writes the text `08` and `0089` without quotes, and the Go
// YAML reader would read them as numbers. The export keeps them text,
// and keeps the values the server wrote as numbers, true/false or null.
func TestExportKeepsTextValuesText(t *testing.T) {
	body := `apiVersion: meho.evoila.com/v1
kind: Settings
spec:
  tenants:
  - id: ` + tenantA + `
    targets:
    - name: idrac-01
      product: idrac
      version: 08
      host: idrac-01.example.test
      port: 443
      verify_tls: true
      notes: null
      extras:
        serial: 0089
        model: 1e5
        count: 7
        ratio: 0.5
`
	srv := exportServer(t, body, nil)
	seedXDGAndToken(t, srv.URL)
	stdout, _, err := runExport(t)
	if err != nil {
		t.Fatal(err)
	}
	entries, err := parseTargetsYAML([]byte(stdout))
	if err != nil {
		t.Fatalf("parseTargetsYAML: %v\n%s", err, stdout)
	}
	entry := entries[0]
	if entry["version"] != "08" {
		t.Errorf("version = %#v", entry["version"])
	}
	if entry["port"] != 443 || entry["verify_tls"] != true || entry["notes"] != nil {
		t.Errorf("port, verify_tls, notes = %#v, %#v, %#v", entry["port"], entry["verify_tls"], entry["notes"])
	}
	extras := entry["extras"].(map[string]any)
	if extras["serial"] != "0089" || extras["model"] != "1e5" {
		t.Errorf("serial, model = %#v, %#v", extras["serial"], extras["model"])
	}
	if extras["count"] != 7 || extras["ratio"] != 0.5 {
		t.Errorf("count, ratio = %#v, %#v", extras["count"], extras["ratio"])
	}
	created, _ := entryToCreateBody(entry)
	raw, err := json.Marshal(created)
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{`"version":"08"`, `"serial":"0089"`, `"count":7`} {
		if !strings.Contains(string(raw), want) {
			t.Errorf("body has no %s: %s", want, raw)
		}
	}
}
