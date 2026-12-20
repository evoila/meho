// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package sessions

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestCheckRedactsJSONObjectKeyWithVendorToken(t *testing.T) {
	tok := "AKIA" + "IOSFODNN7EXA" + "MPLE"
	raw, err := json.Marshal(map[string]any{tok: 42, "status": "ok"})
	if err != nil {
		t.Fatal(err)
	}
	got := checkFile(append(raw, '\n'))
	if len(got.Unsure) != 0 {
		t.Fatalf("expected clean redaction, got unsure=%v", got.Unsure)
	}
	if strings.Contains(string(got.Content), tok) {
		t.Fatalf("token leaked in checked JSON key: %s", string(got.Content))
	}
	var parsed map[string]any
	if err := json.Unmarshal(got.Content, &parsed); err != nil {
		t.Fatalf("checked output is not valid JSON: %v", err)
	}
	if _, ok := parsed["[REDACTED:aws_access_key]"]; !ok {
		if _, ok2 := parsed["[REDACTED:vendor_token]"]; !ok2 {
			t.Fatalf("expected redacted key, got %v", parsed)
		}
	}
	if parsed["status"] != "ok" {
		t.Fatalf("plain entry lost: %v", parsed)
	}
}

func TestCheckHoldsBackCollidingRedactedJSONKeys(t *testing.T) {
	tok1 := "AKIA" + "IOSFODNN7EXA" + "AA11"
	tok2 := "AKIA" + "IOSFODNN7EXA" + "BB22"
	raw, err := json.Marshal(map[string]any{tok1: 1, tok2: 2})
	if err != nil {
		t.Fatal(err)
	}
	got := checkFile(append(raw, '\n'))
	if len(got.Unsure) == 0 {
		t.Fatalf("expected colliding redacted keys to be held back, got content=%s", string(got.Content))
	}
	if strings.Contains(string(got.Content), tok1) || strings.Contains(string(got.Content), tok2) {
		t.Fatalf("token leaked in output: %s", string(got.Content))
	}
}

func TestCheckHoldsBackListsObjectsPairsAndSNMPShapes(t *testing.T) {
	val := "madeup-" + "secret-val-991"
	heldCases := []map[string]any{
		{"credentials": []any{val}},
		{"credentials": map[string]any{"raw": val}},
		{"settings": []any{map[string]any{"name": "PASSWORD", "value": val}}},
		{"settings": []any{map[string]any{"name": "community", "value": val}}},
		{"snmp": map[string]any{"version": "v2c", "community": val}},
		{"snmp_version": "v2c", "community": val},
	}
	for _, payload := range heldCases {
		raw, err := json.Marshal(payload)
		if err != nil {
			t.Fatal(err)
		}
		got := checkFile(append(raw, '\n'))
		if len(got.Unsure) == 0 {
			t.Errorf("expected shape to be held back, got unsure=empty for %s", string(raw))
		}
	}

	plainRaw, err := json.Marshal(map[string]any{"community": "neighborhood-group"})
	if err != nil {
		t.Fatal(err)
	}
	if got := checkFile(append(plainRaw, '\n')); len(got.Unsure) != 0 {
		t.Errorf("plain community outside SNMP should stay allowed, got unsure=%v", got.Unsure)
	}
}
