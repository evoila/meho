// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package operation

import (
	"errors"
	"strings"
	"testing"
)

// A call with reveal_secret gets a link to the web console, never a
// value. The command prints the sentence with the link and exits 1, like
// every refused call.
func TestCallWithRevealPrintsTheConsoleLink(t *testing.T) {
	const link = "https://meho.example.test/ui/operations?connector_id=vault-1.x&op=vault.kv.read"
	const sentence = "MEHO shows secret values only in the web console. " +
		"A person opens this link, runs the read there and sees the value: " + link
	out, err := executeDeliveryCall(t, callDeliveryResponse(t, map[string]any{
		"status": "denied", "op_id": "vault.kv.read", "result": nil,
		"error":    "denied: " + sentence,
		"audit_id": "77777777-7777-7777-7777-777777777777",
		"extras": map[string]any{
			"error_code": "denied", "reason_code": "reveal_console_only",
			"reveal": "console_only", "console_link": link,
		},
	}), false)
	if !errors.Is(err, errOpError) {
		t.Fatalf("a refused reveal must exit like every refused call: %v", err)
	}
	for _, want := range []string{"status=denied", sentence, `"console_link"`} {
		if !strings.Contains(out, want) {
			t.Errorf("output misses %q:\n%s", want, out)
		}
	}
}
