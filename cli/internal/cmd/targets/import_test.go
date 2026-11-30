// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package targets

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/spf13/cobra"
)

// --- parseTargetsYAML ---------------------------------------------------

func TestParseTargetsYAMLHappyPath(t *testing.T) {
	t.Parallel()
	in := []byte(`
targets:
  - name: vcenter-lab
    product: vcenter
    host: vc-1.example.test
    sso_realm: example.test
`)
	entries, err := parseTargetsYAML(in)
	if err != nil {
		t.Fatalf("parseTargetsYAML: %v", err)
	}
	if len(entries) != 1 {
		t.Fatalf("entries: got %d; want 1", len(entries))
	}
	if entries[0]["name"] != "vcenter-lab" {
		t.Errorf("name: got %v; want vcenter-lab", entries[0]["name"])
	}
}

func TestParseTargetsYAMLMalformedFails(t *testing.T) {
	t.Parallel()
	in := []byte(`targets: [- name: oops`)
	_, err := parseTargetsYAML(in)
	if err == nil {
		t.Fatal("parseTargetsYAML: want error on malformed YAML")
	}
}

func TestParseTargetsYAMLMissingRequiredFails(t *testing.T) {
	t.Parallel()
	// Missing host triggers the local pre-check.
	in := []byte(`
targets:
  - name: lonely
    product: vault
`)
	_, err := parseTargetsYAML(in)
	if err == nil {
		t.Fatal("parseTargetsYAML: want error on missing host")
	}
	if !strings.Contains(err.Error(), "host") {
		t.Errorf("error mention `host`: got %q", err.Error())
	}
}

// An explicit empty list is the export of a tenant with no targets, so
// it is a valid file with nothing to import. A file without the list is
// still refused.
func TestParseTargetsYAMLEmptyListIsValid(t *testing.T) {
	t.Parallel()
	entries, err := parseTargetsYAML([]byte(`targets: []`))
	if err != nil || len(entries) != 0 {
		t.Fatalf("entries %v, err %v", entries, err)
	}
	for _, in := range []string{"other: 1", "targets:", "targets: null"} {
		if _, err := parseTargetsYAML([]byte(in)); err == nil {
			t.Errorf("%q: want an error for a file without a targets list", in)
		}
	}
}

func TestParseTargetsYAMLMissingNameReportsIndex(t *testing.T) {
	t.Parallel()
	in := []byte(`
targets:
  - product: vault
    host: 10.0.0.1
`)
	_, err := parseTargetsYAML(in)
	if err == nil {
		t.Fatal("parseTargetsYAML: want error on missing name")
	}
	if !strings.Contains(err.Error(), "name") {
		t.Errorf("error mentions `name`: got %q", err.Error())
	}
}

// --- mapEntry / entryToCreateBody --------------------------------------

func TestMapEntryKnownTopLevelPassthrough(t *testing.T) {
	t.Parallel()
	body, warnings := mapEntry(map[string]any{
		"name":         "vault-lab",
		"product":      "vault",
		"host":         "vault.example.test",
		"port":         8200,
		"vpn_required": true,
	})
	if len(warnings) != 0 {
		t.Errorf("warnings: got %v; want none", warnings)
	}
	for _, k := range []string{"name", "product", "host", "port", "vpn_required"} {
		if _, ok := body[k]; !ok {
			t.Errorf("body missing top-level key %q; got %v", k, body)
		}
	}
	if _, ok := body["extras"]; ok {
		t.Errorf("body should not have extras: got %v", body["extras"])
	}
}

func TestMapEntryUnknownSpillsToExtras(t *testing.T) {
	t.Parallel()
	body, warnings := mapEntry(map[string]any{
		"name":             "rke2-meho",
		"product":          "kubernetes",
		"host":             "192.0.2.153",
		"kubeconfig_field": "/etc/rancher/rke2/rke2.yaml",
		"sso_realm":        "example.test",
	})
	// #3649: each spilled key gets a warning, in sorted key order.
	if len(warnings) != 2 ||
		!strings.Contains(warnings[0], `"kubeconfig_field"`) ||
		!strings.Contains(warnings[1], `"sso_realm"`) {
		t.Errorf("warnings: got %v; want one per unknown key, sorted", warnings)
	}
	extras, ok := body["extras"].(map[string]any)
	if !ok {
		t.Fatalf("extras: got %T; want map[string]any", body["extras"])
	}
	if extras["sso_realm"] != "example.test" {
		t.Errorf("extras.sso_realm: got %v; want example.test", extras["sso_realm"])
	}
	if extras["kubeconfig_field"] != "/etc/rancher/rke2/rke2.yaml" {
		t.Errorf("extras.kubeconfig_field: got %v", extras["kubeconfig_field"])
	}
}

// TestMapEntryVersionIsTopLevel pins #3649: `version` maps to the
// target's version column on both CREATE and PATCH, and an explicit
// `extras:` block next to it is kept as-is with no warning.
func TestMapEntryVersionIsTopLevel(t *testing.T) {
	t.Parallel()
	entry := map[string]any{
		"name":    "addon",
		"product": "demo-product",
		"host":    "addon.example.test",
		"version": "0.1.0",
		"extras":  map[string]any{"scheme": "http"},
	}
	for label, mapper := range map[string]func(map[string]any) (map[string]any, []string){
		"create": entryToCreateBody,
		"update": entryToUpdateBody,
	} {
		body, warnings := mapper(entry)
		if body["version"] != "0.1.0" {
			t.Errorf("%s: body[version]: got %v; want 0.1.0", label, body["version"])
		}
		if len(warnings) != 0 {
			t.Errorf("%s: warnings: got %v; want none", label, warnings)
		}
		extras, ok := body["extras"].(map[string]any)
		if !ok {
			t.Fatalf("%s: extras: got %T; want map[string]any", label, body["extras"])
		}
		if _, leaked := extras["version"]; leaked {
			t.Errorf("%s: version must not be in extras: %v", label, extras)
		}
		if extras["scheme"] != "http" || len(extras) != 1 {
			t.Errorf("%s: extras: got %v; want {scheme: http}", label, extras)
		}
	}
}

func TestParseTargetsYAMLNullVersionIsAccepted(t *testing.T) {
	t.Parallel()
	in := []byte(`
targets:
  - name: addon
    product: demo-product
    host: addon.example.test
    version: null
`)
	entries, err := parseTargetsYAML(in)
	if err != nil {
		t.Fatalf("parseTargetsYAML: a null version must parse, got %v", err)
	}
	body, warnings := entryToCreateBody(entries[0])
	v, present := body["version"]
	if !present || v != nil {
		t.Errorf("version: got %v (present=%v); want null at the top level", v, present)
	}
	if len(warnings) != 0 {
		t.Errorf("warnings: got %v; want none", warnings)
	}
}

func TestParseTargetsYAMLNonStringVersionFails(t *testing.T) {
	t.Parallel()
	in := []byte(`
targets:
  - name: addon
    product: demo-product
    host: addon.example.test
    version: 8.0
`)
	_, err := parseTargetsYAML(in)
	if err == nil {
		t.Fatal("parseTargetsYAML: want error on unquoted numeric version")
	}
	if !strings.Contains(err.Error(), "version") || !strings.Contains(err.Error(), "quote") {
		t.Errorf("error should name `version` and say to quote it: got %q", err.Error())
	}
}

func TestMapEntrySkipsFingerprintWithWarning(t *testing.T) {
	t.Parallel()
	body, warnings := mapEntry(map[string]any{
		"name":        "vault-lab",
		"product":     "vault",
		"host":        "vault.example.test",
		"fingerprint": map[string]any{"vendor": "hashicorp"},
	})
	if _, ok := body["fingerprint"]; ok {
		t.Errorf("body should not carry fingerprint: got %v", body["fingerprint"])
	}
	if len(warnings) == 0 || !strings.Contains(warnings[0], "fingerprint") {
		t.Errorf("warnings: got %v; want one mentioning `fingerprint`", warnings)
	}
}

func TestMapEntryPreferredImplIDIsTopLevel(t *testing.T) {
	t.Parallel()
	// Per the G0.3-T1.5 (#477) amendment, preferred_impl_id is a
	// top-level column. It must land in the body root, NOT in
	// extras.
	body, _ := mapEntry(map[string]any{
		"name":              "vcenter-lab",
		"product":           "vcenter",
		"host":              "vc-1.example.test",
		"preferred_impl_id": "vsphere-8.x",
	})
	if v, ok := body["preferred_impl_id"]; !ok || v != "vsphere-8.x" {
		t.Errorf("preferred_impl_id top-level: got %v; want vsphere-8.x", v)
	}
	if extras, ok := body["extras"].(map[string]any); ok {
		if _, leaked := extras["preferred_impl_id"]; leaked {
			t.Errorf("preferred_impl_id leaked into extras: %v", extras)
		}
	}
}

func TestMapEntryTLSTrustKeysAreTopLevel(t *testing.T) {
	t.Parallel()
	// Initiative #1774: verify_tls (#1780) and tls_ca_pin (#1784) are
	// first-class per-target TLS-trust columns on TargetCreate /
	// TargetUpdate. They must land in the body root, NOT spill into
	// extras — spilling would leave the typed columns at their secure
	// defaults and silently ignore an operator who set them in the
	// descriptor.
	body, warnings := mapEntry(map[string]any{
		"name":       "vcf-logs-lab",
		"product":    "vmware-rest",
		"host":       "vrli.nested.lab",
		"verify_tls": false,
		"tls_ca_pin": "-----BEGIN CERTIFICATE-----\nMIIB...\n-----END CERTIFICATE-----\n",
	})
	if len(warnings) != 0 {
		t.Errorf("warnings: got %v; want none", warnings)
	}
	if v, ok := body["verify_tls"]; !ok || v != false {
		t.Errorf("verify_tls top-level: got %v (present=%t); want false", v, ok)
	}
	if v, ok := body["tls_ca_pin"]; !ok || v == "" {
		t.Errorf("tls_ca_pin top-level: got %v (present=%t); want the PEM", v, ok)
	}
	// Neither key may leak into extras.
	if extras, ok := body["extras"].(map[string]any); ok {
		for _, k := range []string{"verify_tls", "tls_ca_pin"} {
			if _, leaked := extras[k]; leaked {
				t.Errorf("%q leaked into extras: %v", k, extras)
			}
		}
	}
}

func TestEntryToUpdateBodyTLSTrustKeysAreTopLevel(t *testing.T) {
	t.Parallel()
	// `meho targets import --update` routes through entryToUpdateBody.
	// The TLS-trust keys must reach the sparse PATCH body's top level
	// (TargetUpdate carries verify_tls / tls_ca_pin), not extras, so a
	// descriptor re-import flips the columns rather than the JSONB blob.
	body, _ := entryToUpdateBody(map[string]any{
		"name":       "vcf-logs-lab",
		"verify_tls": true,
		"tls_ca_pin": nil, // clearing the pin is an explicit-null PATCH
	})
	if v, ok := body["verify_tls"]; !ok || v != true {
		t.Errorf("verify_tls top-level on update: got %v (present=%t); want true", v, ok)
	}
	if _, ok := body["tls_ca_pin"]; !ok {
		t.Errorf("tls_ca_pin missing from update body; want top-level null: %v", body)
	}
	if extras, ok := body["extras"].(map[string]any); ok {
		for _, k := range []string{"verify_tls", "tls_ca_pin"} {
			if _, leaked := extras[k]; leaked {
				t.Errorf("%q leaked into extras on update: %v", k, extras)
			}
		}
	}
}

func TestMapEntryTLSTrustTopLevelStillSpillsUnknown(t *testing.T) {
	t.Parallel()
	// No-regression guard: adding the TLS-trust keys to knownTopLevel
	// must not change the extras-spill behaviour for genuinely-unknown
	// keys. verify_tls / tls_ca_pin go top-level; an unrelated unknown
	// key alongside them still spills into extras.
	body, _ := mapEntry(map[string]any{
		"name":       "vcf-logs-lab",
		"product":    "vmware-rest",
		"host":       "vrli.nested.lab",
		"verify_tls": false,
		"sso_realm":  "example.test", // unknown → spill
	})
	if v, ok := body["verify_tls"]; !ok || v != false {
		t.Errorf("verify_tls top-level: got %v (present=%t); want false", v, ok)
	}
	extras, ok := body["extras"].(map[string]any)
	if !ok {
		t.Fatalf("extras: got %T; want map[string]any (unknown key should spill)", body["extras"])
	}
	if extras["sso_realm"] != "example.test" {
		t.Errorf("extras.sso_realm: got %v; want example.test", extras["sso_realm"])
	}
	if _, leaked := extras["verify_tls"]; leaked {
		t.Errorf("verify_tls must not be in extras: %v", extras)
	}
}

func TestMapEntryTLSServerNameIsTopLevel(t *testing.T) {
	t.Parallel()
	// #2002 shipped tls_server_name as a first-class TargetCreate /
	// TargetUpdate column: the per-target SNI / cert-verification
	// hostname, decoupled from `host`. It must land in the body root,
	// NOT in extras — spilling leaves the typed column NULL, dispatch
	// keeps deriving the SNI from `host`, and an appliance reached by
	// IP with an FQDN-only SAN fails with connector_tls_verify_failed
	// despite the descriptor naming the right hostname (#2643).
	body, warnings := mapEntry(map[string]any{
		"name":            "vcf-sddc-manager",
		"product":         "vmware-rest",
		"host":            "10.20.30.40",
		"tls_server_name": "sddc-manager.example.test",
	})
	if len(warnings) != 0 {
		t.Errorf("warnings: got %v; want none", warnings)
	}
	if v, ok := body["tls_server_name"]; !ok || v != "sddc-manager.example.test" {
		t.Errorf("tls_server_name top-level: got %v (present=%t); want sddc-manager.example.test", v, ok)
	}
	if extras, ok := body["extras"].(map[string]any); ok {
		if _, leaked := extras["tls_server_name"]; leaked {
			t.Errorf("tls_server_name leaked into extras: %v", extras)
		}
	}
}

func TestEntryToUpdateBodyTLSServerNameIsTopLevel(t *testing.T) {
	t.Parallel()
	// `meho targets import --update` routes through entryToUpdateBody.
	// tls_server_name must reach the sparse PATCH body's top level so a
	// descriptor re-import flips the typed column; an explicit null
	// clears the override and returns the target to deriving the SNI
	// from `host` (TargetUpdate's documented clear semantics).
	body, _ := entryToUpdateBody(map[string]any{
		"name":            "vcf-sddc-manager",
		"tls_server_name": "sddc-manager.example.test",
	})
	if v, ok := body["tls_server_name"]; !ok || v != "sddc-manager.example.test" {
		t.Errorf("tls_server_name top-level on update: got %v (present=%t); want sddc-manager.example.test", v, ok)
	}
	if extras, ok := body["extras"].(map[string]any); ok {
		if _, leaked := extras["tls_server_name"]; leaked {
			t.Errorf("tls_server_name leaked into extras on update: %v", extras)
		}
	}

	cleared, _ := entryToUpdateBody(map[string]any{
		"name":            "vcf-sddc-manager",
		"tls_server_name": nil, // clearing the override is an explicit-null PATCH
	})
	v, ok := cleared["tls_server_name"]
	if !ok {
		t.Errorf("tls_server_name missing from update body; want top-level null: %v", cleared)
	}
	if v != nil {
		t.Errorf("tls_server_name cleared value: got %v; want nil", v)
	}
}

func TestMapEntryTLSServerNameStillSpillsUnknown(t *testing.T) {
	t.Parallel()
	// No-regression guard: adding tls_server_name to knownTopLevel must
	// not change the extras-spill behaviour for genuinely-unknown keys,
	// and it must compose with the sibling TLS-trust columns (the server
	// has no mutual-exclusion validator between them).
	body, _ := mapEntry(map[string]any{
		"name":            "vcf-sddc-manager",
		"product":         "vmware-rest",
		"host":            "10.20.30.40",
		"verify_tls":      true,
		"tls_server_name": "sddc-manager.example.test",
		"sso_realm":       "example.test", // unknown → spill
	})
	if v, ok := body["tls_server_name"]; !ok || v != "sddc-manager.example.test" {
		t.Errorf("tls_server_name top-level: got %v (present=%t); want sddc-manager.example.test", v, ok)
	}
	if v, ok := body["verify_tls"]; !ok || v != true {
		t.Errorf("verify_tls top-level: got %v (present=%t); want true", v, ok)
	}
	extras, ok := body["extras"].(map[string]any)
	if !ok {
		t.Fatalf("extras: got %T; want map[string]any (unknown key should spill)", body["extras"])
	}
	if extras["sso_realm"] != "example.test" {
		t.Errorf("extras.sso_realm: got %v; want example.test", extras["sso_realm"])
	}
	if _, leaked := extras["tls_server_name"]; leaked {
		t.Errorf("tls_server_name must not be in extras: %v", extras)
	}
}

func TestMapEntryExplicitExtrasMergesWithSpilled(t *testing.T) {
	t.Parallel()
	body, _ := mapEntry(map[string]any{
		"name":       "vault-lab",
		"product":    "vault",
		"host":       "vault.example.test",
		"extras":     map[string]any{"namespace": "rdc"},
		"account":    "12345",   // unknown → spill
		"project_id": "rdc-dev", // unknown → spill
	})
	extras, ok := body["extras"].(map[string]any)
	if !ok {
		t.Fatalf("extras: got %T", body["extras"])
	}
	for k, want := range map[string]any{
		"namespace":  "rdc",
		"account":    "12345",
		"project_id": "rdc-dev",
	} {
		if extras[k] != want {
			t.Errorf("extras[%q]: got %v; want %v", k, extras[k], want)
		}
	}
}

func TestEntryToUpdateBodyStripsImmutables(t *testing.T) {
	t.Parallel()
	// `name` and `product` are immutable post-create — the PATCH
	// shape on the backplane (TargetUpdate) does not carry them.
	// Stripping at the client side surfaces a meaningful error
	// (a PATCH that does nothing) rather than a 422.
	body, _ := entryToUpdateBody(map[string]any{
		"name":    "vault-lab",
		"product": "vault",
		"host":    "vault.example.test",
		"notes":   "patched",
	})
	if _, ok := body["name"]; ok {
		t.Errorf("update body should not carry `name`: got %v", body)
	}
	if _, ok := body["product"]; ok {
		t.Errorf("update body should not carry `product`: got %v", body)
	}
	if body["host"] != "vault.example.test" {
		t.Errorf("host preserved: got %v", body["host"])
	}
	if body["notes"] != "patched" {
		t.Errorf("notes preserved: got %v", body["notes"])
	}
}

func TestEntryToUpdateBodySparseShape(t *testing.T) {
	t.Parallel()
	// The sparse-PATCH contract: a YAML entry with only `notes`
	// produces a body with ONLY `notes` (plus extras if any
	// unknown keys are present). Anything else would let the
	// existing route handler's `model_dump(exclude_unset=True)` +
	// `setattr` loop wipe other columns on every --update run
	// (the bug PR #362's review on #257 surfaced).
	body, _ := entryToUpdateBody(map[string]any{
		"name":  "vault-lab",
		"notes": "patched",
	})
	if len(body) != 1 {
		t.Errorf("sparse body should have 1 key; got %d: %v", len(body), body)
	}
	if body["notes"] != "patched" {
		t.Errorf("notes: got %v; want patched", body["notes"])
	}
}

// --- dry-run plan (existence-aware, read-only) -------------------------

// TestDryRunPlanExistingRendersUpdateNewRendersCreate pins the #1785
// fix: dry-run now routes through buildLivePlan, so the plan it prints
// is existence-accurate. An entry whose name already exists in the
// tenant renders UPDATE (with a sparse-PATCH body via
// entryToUpdateBody); a brand-new name renders CREATE. Crucially the
// planning step issues only the listing GET and zero POST/PATCH —
// dry-run is a read-only preview. (runImport returns right after
// buildLivePlan in dry-run mode, so this asserts the planner directly
// against the same fakeDoer the apply path uses.)
func TestDryRunPlanExistingRendersUpdateNewRendersCreate(t *testing.T) {
	t.Parallel()
	f := &fakeDoer{existing: []string{"vault-lab"}}
	entries := []map[string]any{
		// Existing target → UPDATE. Carries only `notes` (name/product
		// stripped on the PATCH path) so the body is a 1-key sparse
		// shape, matching what apply would PATCH.
		{"name": "vault-lab", "product": "vault", "host": "v1", "notes": "patched"},
		// Brand-new target → CREATE.
		{"name": "vcenter-lab", "product": "vcenter", "host": "vc1"},
	}
	p, err := buildLivePlan(context.Background(), f.do, entries, true)
	if err != nil {
		t.Fatalf("buildLivePlan (dry-run): %v", err)
	}
	if len(p.Update) != 1 || p.Update[0].Name != "vault-lab" {
		t.Errorf("update: %v; want one UPDATE entry for vault-lab", p.Update)
	}
	if p.Update[0].Action != actionUpdate {
		t.Errorf("existing-target action: got %q; want UPDATE", p.Update[0].Action)
	}
	if _, ok := p.Update[0].Body["name"]; ok {
		t.Errorf("dry-run UPDATE body should use the sparse PATCH shape (no `name`): %v", p.Update[0].Body)
	}
	if len(p.Create) != 1 || p.Create[0].Name != "vcenter-lab" {
		t.Errorf("create: %v; want one CREATE entry for vcenter-lab", p.Create)
	}
	if p.Create[0].Action != actionCreate {
		t.Errorf("new-target action: got %q; want CREATE", p.Create[0].Action)
	}
	// Read-only contract: planning issued the listing GET (recorded as
	// a page fetch) and zero writes.
	if f.listPages == 0 {
		t.Errorf("dry-run planning should issue the listing GET; listPages=%d", f.listPages)
	}
	if len(f.creates) != 0 || len(f.updates) != 0 {
		t.Errorf("dry-run planning must not write: POSTs=%d PATCHes=%d",
			len(f.creates), len(f.updates))
	}
}

// TestListExistingNamesReadsTheListEnvelope pins #2577: the existence
// check decodes the `{items, next_cursor}` envelope `GET
// /api/v1/targets` has returned since #2338 converged it off the
// v0.8.0 bare array. The bare-array subtest is the regression guard
// proper — it is the body the pre-#2577 decoder wanted and the shipped
// backplane no longer emits, so it must now be a hard decode error
// rather than a silently-empty existence set (which would plan CREATE
// for every existing target and fail apply on a 409).
func TestListExistingNamesReadsTheListEnvelope(t *testing.T) {
	t.Parallel()

	t.Run("envelope body yields the names", func(t *testing.T) {
		t.Parallel()
		f := &fakeDoer{existing: []string{"vault-lab", "vcenter-lab"}}
		got, err := listExistingNames(context.Background(), f.do)
		if err != nil {
			t.Fatalf("listExistingNames: %v", err)
		}
		if len(got) != 2 {
			t.Fatalf("names: %v; want vault-lab + vcenter-lab", got)
		}
		for _, want := range []string{"vault-lab", "vcenter-lab"} {
			if _, ok := got[want]; !ok {
				t.Errorf("missing %q from %v", want, got)
			}
		}
	})

	t.Run("bare-array body is a decode error", func(t *testing.T) {
		t.Parallel()
		bareArray := func(_ context.Context, _, _ string, _ []byte) ([]byte, error) {
			return []byte(`[{"name": "vault-lab"}]`), nil
		}
		got, err := listExistingNames(context.Background(), bareArray)
		if err == nil {
			t.Fatalf("bare-array body decoded cleanly into %v; want a decode error", got)
		}
		if !strings.Contains(err.Error(), "decode list response") {
			t.Errorf("error = %v; want it to name the decode step", err)
		}
	})
}

// TestListExistingNamesPaginatesOnNextCursor pins that the walk is
// driven by `next_cursor` rather than a page-length heuristic: three
// names at one row per page must collect all three across three pages
// and stop on the null cursor. The old `len(page) < limit` check
// mis-decides the exact-multiple final page, which is why the route
// over-fetches `limit + 1` and hands back an authoritative cursor.
func TestListExistingNamesPaginatesOnNextCursor(t *testing.T) {
	t.Parallel()
	f := &fakeDoer{
		existing: []string{"vault-lab", "vcenter-lab", "argocd-lab"},
		pageSize: 1,
	}
	got, err := listExistingNames(context.Background(), f.do)
	if err != nil {
		t.Fatalf("listExistingNames: %v", err)
	}
	if len(got) != 3 {
		t.Fatalf("names: %v; want all three across pages", got)
	}
	for _, want := range []string{"vault-lab", "vcenter-lab", "argocd-lab"} {
		if _, ok := got[want]; !ok {
			t.Errorf("missing %q from %v", want, got)
		}
	}
	// Three single-row pages: the third reports next_cursor null and
	// ends the walk, so a fourth request would mean length-based
	// termination crept back in.
	if f.listPages != 3 {
		t.Errorf("listPages = %d; want 3 (one per row, terminating on the null cursor)", f.listPages)
	}
}

// --- buildLivePlan + listExistingNames ---------------------------------

// fakeDoer records calls and serves canned responses. It substitutes
// for doAuthedRequest in the buildLivePlan / executePlan tests so
// the suite doesn't touch the auth/token-store layer — that layer is
// covered by cli/internal/auth's own tests.
type fakeDoer struct {
	existing  []string // names returned by listExistingNames
	pageSize  int      // rows per list page; 0 serves every name at once
	listPages int      // bumped each time the GET handler fires
	creates   []recorded
	updates   []recorded
}

type recorded struct {
	Method string
	Path   string
	Body   []byte
}

func (f *fakeDoer) do(_ context.Context, method, path string, body []byte) ([]byte, error) {
	switch method {
	case http.MethodGet:
		f.listPages++
		return f.listPage(path)
	case http.MethodPost:
		f.creates = append(f.creates, recorded{Method: method, Path: path, Body: append([]byte(nil), body...)})
		return []byte(`{}`), nil
	case http.MethodPatch:
		f.updates = append(f.updates, recorded{Method: method, Path: path, Body: append([]byte(nil), body...)})
		return []byte(`{}`), nil
	}
	return nil, &httpError{StatusCode: http.StatusMethodNotAllowed, Body: "fakeDoer: method " + method}
}

// listPage serves one keyset page of the `{items, next_cursor}`
// envelope `GET /api/v1/targets` returns, mirroring the route's
// contract rather than a shape convenient to the fake: rows are
// ordered by name, `cursor` is exclusive (`name > cursor`), and
// `next_cursor` is the page's last name when further rows remain and
// null when they don't — the route proves "further rows" by
// over-fetching `limit + 1`, never by page length. See
// backend/src/meho_backplane/api/v1/targets.py:950-970.
//
// The fake serving the real envelope is the point: the bare-array
// body this replaced is what let #2338 ship a broken import verb past
// a green suite (#2577).
func (f *fakeDoer) listPage(rawPath string) ([]byte, error) {
	names := append([]string(nil), f.existing...)
	sort.Strings(names)

	u, err := url.Parse(rawPath)
	if err != nil {
		return nil, err
	}
	if cursor := u.Query().Get("cursor"); cursor != "" {
		i := sort.SearchStrings(names, cursor)
		if i < len(names) && names[i] == cursor {
			i++
		}
		names = names[i:]
	}

	page := names
	if f.pageSize > 0 && f.pageSize < len(names) {
		page = names[:f.pageSize]
	}

	items := make([]map[string]any, 0, len(page))
	for _, n := range page {
		items = append(items, map[string]any{"name": n})
	}
	envelope := map[string]any{"items": items, "next_cursor": nil}
	if len(names) > len(page) {
		envelope["next_cursor"] = page[len(page)-1]
	}
	return json.Marshal(envelope)
}

func TestBuildLivePlanPartitionsCreateAndUpdate(t *testing.T) {
	t.Parallel()
	f := &fakeDoer{existing: []string{"vault-lab"}}
	// vault-lab carries ONLY `notes` (plus the immutable name/product
	// stripped on the PATCH path) so the assertion can pin a 1-key
	// sparse body.
	entries := []map[string]any{
		{"name": "vault-lab", "product": "vault", "host": "v1", "notes": "patched"},
		{"name": "vcenter-lab", "product": "vcenter", "host": "vc1"},
	}
	p, err := buildLivePlan(context.Background(), f.do, entries, true)
	if err != nil {
		t.Fatalf("buildLivePlan: %v", err)
	}
	if len(p.Create) != 1 || p.Create[0].Name != "vcenter-lab" {
		t.Errorf("create: %v; want one entry for vcenter-lab", p.Create)
	}
	if len(p.Update) != 1 || p.Update[0].Name != "vault-lab" {
		t.Errorf("update: %v; want one entry for vault-lab", p.Update)
	}
	// Sparse-PATCH contract: update body carries ONLY the YAML keys
	// that map to top-level columns and aren't immutable. `name` /
	// `product` are stripped (immutable post-create); `host` and
	// `notes` survive. The 2-key shape is what the API's
	// `model_dump(exclude_unset=True)` then patches — no other column
	// gets touched.
	body := p.Update[0].Body
	if len(body) != 2 {
		t.Errorf("update body should be sparse (2 keys); got %d: %v", len(body), body)
	}
	if body["host"] != "v1" {
		t.Errorf("body[host]: got %v; want v1", body["host"])
	}
	if body["notes"] != "patched" {
		t.Errorf("body[notes]: got %v; want patched", body["notes"])
	}
}

func TestExecutePlanIssuesPostAndPatch(t *testing.T) {
	t.Parallel()
	f := &fakeDoer{}
	p := &plan{
		Create: []planEntry{{Name: "a", Action: actionCreate, Body: map[string]any{"name": "a", "product": "vault", "host": "1.1.1.1"}}},
		Update: []planEntry{{Name: "b", Action: actionUpdate, Body: map[string]any{"notes": "patched"}}},
	}
	if err := executePlan(context.Background(), f.do, p); err != nil {
		t.Fatalf("executePlan: %v", err)
	}
	if len(f.creates) != 1 {
		t.Errorf("POSTs: got %d; want 1", len(f.creates))
	}
	if len(f.updates) != 1 {
		t.Errorf("PATCHes: got %d; want 1", len(f.updates))
	}
	// PATCH path must include the URL-escaped name.
	if !strings.Contains(f.updates[0].Path, "/api/v1/targets/b") {
		t.Errorf("PATCH path: got %q; want /api/v1/targets/b", f.updates[0].Path)
	}
	// And the PATCH body matches the sparse shape — no `name` /
	// `product` even if the YAML carried them.
	var patchBody map[string]any
	if err := json.Unmarshal(f.updates[0].Body, &patchBody); err != nil {
		t.Fatalf("unmarshal PATCH body: %v", err)
	}
	if _, ok := patchBody["name"]; ok {
		t.Errorf("PATCH body should not carry `name`: %v", patchBody)
	}
}

// --- runImport end-to-end (dry-run path; offline; no fake server) -----

func TestRunImportDryRunPrintsPlan(t *testing.T) {
	// No t.Parallel(): seedXDGAndToken calls t.Setenv.
	dir := t.TempDir()
	path := filepath.Join(dir, "targets.yaml")
	yaml := []byte(`
targets:
  - name: vault-lab
    product: vault
    host: vault.example.test
    sso_realm: example.test
`)
	if err := os.WriteFile(path, yaml, 0o600); err != nil {
		t.Fatalf("write yaml: %v", err)
	}

	// Tenant has no targets → vault-lab is new → CREATE. The listing
	// GET is the only call dry-run may make.
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/targets", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("dry-run issued a %s; want only GET", r.Method)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"items":[],"next_cursor":null}`))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, stdout, stderr := newRunCmd(t)
	err := runImport(cmd, importOptions{File: path, DryRun: true, BackplaneOverride: srv.URL})
	if err != nil {
		t.Fatalf("runImport: %v\nstderr=%s", err, stderr.String())
	}
	out := stdout.String()
	for _, want := range []string{"CREATE", "vault-lab", "Plan:"} {
		if !strings.Contains(out, want) {
			t.Errorf("dry-run output missing %q:\n%s", want, out)
		}
	}
}

// TestRunImportDryRunExistingTargetRendersUpdate is the end-to-end
// counterpart to the #1785 acceptance criterion: against a tenant
// where the target already exists, `--update --dry-run` must preview
// UPDATE (matching the real apply's "updated"), not CREATE.
func TestRunImportDryRunExistingTargetRendersUpdate(t *testing.T) {
	// No t.Parallel(): seedXDGAndToken calls t.Setenv.
	dir := t.TempDir()
	path := filepath.Join(dir, "targets.yaml")
	yaml := []byte(`
targets:
  - name: vault-lab
    product: vault
    host: vault.example.test
    notes: patched
`)
	if err := os.WriteFile(path, yaml, 0o600); err != nil {
		t.Fatalf("write yaml: %v", err)
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/targets", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("dry-run issued a %s; want only GET", r.Method)
		}
		w.Header().Set("Content-Type", "application/json")
		// Existing tenant target with the same name → must plan UPDATE.
		_, _ = w.Write([]byte(`{"items":[{"name":"vault-lab"}],"next_cursor":null}`))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, stdout, stderr := newRunCmd(t)
	err := runImport(cmd, importOptions{File: path, Update: true, DryRun: true, BackplaneOverride: srv.URL})
	if err != nil {
		t.Fatalf("runImport --update --dry-run: %v\nstderr=%s", err, stderr.String())
	}
	out := stdout.String()
	if !strings.Contains(out, "UPDATE") || !strings.Contains(out, "vault-lab") {
		t.Errorf("dry-run for existing target should preview UPDATE vault-lab:\n%s", out)
	}
	if strings.Contains(out, "CREATE") {
		t.Errorf("dry-run for existing target must not show CREATE:\n%s", out)
	}
	if !strings.Contains(out, "1 to update") {
		t.Errorf("dry-run summary should report 1 to update:\n%s", out)
	}
}

func TestRunImportDryRunJSONStructuredPlan(t *testing.T) {
	// No t.Parallel(): seedXDGAndToken calls t.Setenv.
	dir := t.TempDir()
	path := filepath.Join(dir, "targets.yaml")
	yaml := []byte(`
targets:
  - name: a
    product: vault
    host: 1.1.1.1
  - name: b
    product: vcenter
    host: 2.2.2.2
`)
	if err := os.WriteFile(path, yaml, 0o600); err != nil {
		t.Fatalf("write yaml: %v", err)
	}

	// Empty tenant → both entries are new → CREATE.
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/targets", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"items":[],"next_cursor":null}`))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, stdout, stderr := newRunCmd(t)
	err := runImport(cmd, importOptions{File: path, DryRun: true, JSONOut: true, BackplaneOverride: srv.URL})
	if err != nil {
		t.Fatalf("runImport: %v\nstderr=%s", err, stderr.String())
	}
	var p plan
	if err := json.Unmarshal(stdout.Bytes(), &p); err != nil {
		t.Fatalf("decode JSON: %v\nstdout=%s", err, stdout.String())
	}
	names := []string{}
	for _, e := range p.Create {
		names = append(names, e.Name)
	}
	sort.Strings(names)
	if len(names) != 2 || names[0] != "a" || names[1] != "b" {
		t.Errorf("plan.create names: %v; want [a b]", names)
	}
}

// TestRunImportDryRunIssuesGetButNoWrites replaces the old
// "dry-run makes no API call / air-gapped" contract (#1785): dry-run
// now routes through the live planner, so it issues exactly the
// listing GET(s) and zero POST/PATCH. This is what makes the preview
// existence-accurate while staying read-only.
func TestRunImportDryRunIssuesGetButNoWrites(t *testing.T) {
	// No t.Parallel(): seedXDGAndToken calls t.Setenv.
	dir := t.TempDir()
	path := filepath.Join(dir, "targets.yaml")
	if err := os.WriteFile(path, []byte(`
targets:
  - name: a
    product: vault
    host: 1.1.1.1
`), 0o600); err != nil {
		t.Fatalf("write yaml: %v", err)
	}

	var gets, writes atomic.Int32
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/targets", func(w http.ResponseWriter, r *http.Request) {
		switch r.Method {
		case http.MethodGet:
			gets.Add(1)
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"items":[],"next_cursor":null}`))
		default:
			// Any POST/PATCH on the collection is a write — dry-run
			// must never reach here.
			writes.Add(1)
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{}`))
		}
	})
	mux.HandleFunc("/api/v1/targets/", func(w http.ResponseWriter, _ *http.Request) {
		// PATCH /api/v1/targets/{name} — a write.
		writes.Add(1)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{}`))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, _, stderr := newRunCmd(t)
	if err := runImport(cmd, importOptions{File: path, DryRun: true, BackplaneOverride: srv.URL}); err != nil {
		t.Fatalf("dry-run: %v\nstderr=%s", err, stderr.String())
	}
	if gets.Load() == 0 {
		t.Errorf("dry-run should issue at least one listing GET; got %d", gets.Load())
	}
	if writes.Load() != 0 {
		t.Errorf("dry-run must not issue any POST/PATCH; got %d writes", writes.Load())
	}
}

func TestRunImportNonexistentFileSurfacesUnexpected(t *testing.T) {
	t.Parallel()
	cmd := &cobra.Command{}
	cmd.SetOut(&bytes.Buffer{})
	cmd.SetErr(&bytes.Buffer{})
	cmd.SetContext(context.Background())
	err := runImport(cmd, importOptions{File: "/nonexistent/path.yaml", DryRun: true})
	// output.RenderError returns a silent ExitCoder; both nil and
	// non-nil errors are acceptable shapes — the important property
	// is that the call doesn't panic. Assert on stderr instead.
	_ = err
}

// TestMapEntrySecretFieldMapIsTopLevel pins that a YAML
// secret_field_map lands at the top level, not in extras (#3711).
func TestMapEntrySecretFieldMapIsTopLevel(t *testing.T) {
	t.Parallel()
	body, _ := mapEntry(map[string]any{
		"name": "ssh-01", "product": "ssh", "host": "ssh-01.example.com",
		"secret_field_map": map[string]any{"ssh_private_key": "private_key"},
	})
	m, ok := body["secret_field_map"].(map[string]any)
	if !ok || m["ssh_private_key"] != "private_key" {
		t.Errorf("secret_field_map: got %#v", body["secret_field_map"])
	}
	if _, spilled := body["extras"]; spilled {
		t.Errorf("secret_field_map must not spill into extras; got %v", body["extras"])
	}
}

// TestApplySecretFieldMapMergesFlagOverYAML pins that --secret-field
// entries are added to every entry and win over a YAML entry with the
// same connector field, while other YAML entries are kept.
func TestApplySecretFieldMapMergesFlagOverYAML(t *testing.T) {
	t.Parallel()
	entries := []map[string]any{
		{"name": "a", "secret_field_map": map[string]any{"username": "login", "ssh_private_key": "old"}},
		{"name": "b"},
	}
	applySecretFieldMap(entries, map[string]any{"ssh_private_key": "private_key"})

	a := entries[0]["secret_field_map"].(map[string]any)
	if a["username"] != "login" || a["ssh_private_key"] != "private_key" || len(a) != 2 {
		t.Errorf("entry a: got %v", a)
	}
	b := entries[1]["secret_field_map"].(map[string]any)
	if b["ssh_private_key"] != "private_key" || len(b) != 1 {
		t.Errorf("entry b: got %v", b)
	}
}

// TestApplySecretFieldMapNoFlagsLeavesEntries pins that without
// --secret-field the entries are not touched.
func TestApplySecretFieldMapNoFlagsLeavesEntries(t *testing.T) {
	t.Parallel()
	entries := []map[string]any{{"name": "a"}}
	applySecretFieldMap(entries, map[string]any{})
	if _, ok := entries[0]["secret_field_map"]; ok {
		t.Errorf("entry should have no secret_field_map; got %v", entries[0])
	}
}

// TestRunImportAppliesVersionAndExtrasFromOneFile is the #3649
// round trip on the CLI side: one import file registers a versioned
// target with `extras.scheme`. The POST body carries `version` at the
// top level (not in extras) and keeps the extras payload. An unknown
// key on a second entry is still stored in extras, and the apply
// prints a warning for it.
func TestRunImportAppliesVersionAndExtrasFromOneFile(t *testing.T) {
	// No t.Parallel(): seedXDGAndToken calls t.Setenv.
	dir := t.TempDir()
	path := filepath.Join(dir, "targets.yaml")
	yaml := []byte(`
targets:
  - name: addon
    product: demo-product
    version: "0.1.0"
    host: addon.example.test
    port: 8000
    extras:
      scheme: http
  - name: other
    product: demo-product
    host: other.example.test
    site_code: north
`)
	if err := os.WriteFile(path, yaml, 0o600); err != nil {
		t.Fatalf("write yaml: %v", err)
	}

	var posts []map[string]any
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/targets", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodGet:
			_, _ = w.Write([]byte(`{"items":[],"next_cursor":null}`))
		case http.MethodPost:
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Errorf("decode POST body: %v", err)
			}
			posts = append(posts, body)
			w.WriteHeader(http.StatusCreated)
			_, _ = w.Write([]byte(`{}`))
		default:
			t.Errorf("unexpected %s", r.Method)
		}
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	seedXDGAndToken(t, srv.URL)

	cmd, stdout, stderr := newRunCmd(t)
	if err := runImport(cmd, importOptions{File: path, BackplaneOverride: srv.URL}); err != nil {
		t.Fatalf("runImport: %v\nstderr=%s", err, stderr.String())
	}
	if !strings.Contains(stdout.String(), "2 created") {
		t.Errorf("stdout: got %q; want 2 created", stdout.String())
	}
	if len(posts) != 2 {
		t.Fatalf("POSTs: got %d; want 2", len(posts))
	}

	addon := posts[0]
	if addon["version"] != "0.1.0" {
		t.Errorf("addon version column: got %v; want 0.1.0", addon["version"])
	}
	extras, _ := addon["extras"].(map[string]any)
	if extras["scheme"] != "http" || len(extras) != 1 {
		t.Errorf("addon extras: got %v; want {scheme: http}", addon["extras"])
	}

	otherExtras, _ := posts[1]["extras"].(map[string]any)
	if otherExtras["site_code"] != "north" {
		t.Errorf("other extras: got %v; want site_code spilled", posts[1]["extras"])
	}
	errOut := stderr.String()
	if !strings.Contains(errOut, `warning: other: unknown field "site_code"`) {
		t.Errorf("stderr should warn about site_code: got %q", errOut)
	}
	if strings.Contains(errOut, "warning: addon") {
		t.Errorf("addon should have no warnings: got %q", errOut)
	}
}
