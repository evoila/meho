// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package api

import (
	"encoding/json"
	"strings"
	"testing"
)

// TestTargetFormClassKeepsNullTestOperationRun checks that a class with no
// test read keeps "test_operation_run": null through a decode and an
// encode, and that a value is kept as that value.
func TestTargetFormClassKeepsNullTestOperationRun(t *testing.T) {
	var none TargetFormClass
	if err := json.Unmarshal([]byte(`{"impl_id":"x","test_operation_run":null}`), &none); err != nil {
		t.Fatalf("decode null: %v", err)
	}
	if none.TestOperationRun != nil {
		t.Fatalf("test_operation_run = %+v, want nil", none.TestOperationRun)
	}
	out, err := json.Marshal(none)
	if err != nil {
		t.Fatalf("encode: %v", err)
	}
	if !strings.Contains(string(out), `"test_operation_run":null`) {
		t.Fatalf("encoded %s, want test_operation_run null", out)
	}

	var some TargetFormClass
	body := `{"impl_id":"x","test_operation_run":{"can_run":false,"code":"not_allowed","reason":"r"}}`
	if err := json.Unmarshal([]byte(body), &some); err != nil {
		t.Fatalf("decode value: %v", err)
	}
	run := some.TestOperationRun
	if run == nil || run.CanRun || run.Code == nil || *run.Code != "not_allowed" {
		t.Fatalf("test_operation_run = %+v, want can_run false, code not_allowed", run)
	}
}
