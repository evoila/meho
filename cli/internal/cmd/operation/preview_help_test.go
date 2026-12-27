// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package operation

import (
	"strings"
	"testing"
)

// TestPreviewHelpSaysWhichAuditRowIsWritten — the help must not say that a
// preview writes no audit row at all. The operation writes none, but the
// HTTP request writes one request row by default.
func TestPreviewHelpSaysWhichAuditRowIsWritten(t *testing.T) {
	long := newPreviewCmd().Long
	for _, want := range []string{
		"no audit row is written for it",
		"http.post:/api/v1/operations/preview",
		"REQUEST_USAGE_RETENTION_DAYS is set",
	} {
		if !strings.Contains(long, want) {
			t.Errorf("preview help must contain %q; got:\n%s", want, long)
		}
	}
	if strings.Contains(long, "Nothing is sent and no audit row is written.") {
		t.Errorf("preview help still says no audit row is written at all:\n%s", long)
	}
}

// TestPreviewHelpNamesEveryKindWithNoPreview — the help names each kind of
// operation that gets no preview, with the same words as the MCP tool text.
func TestPreviewHelpNamesEveryKindWithNoPreview(t *testing.T) {
	long := newPreviewCmd().Long
	for _, want := range []string{
		"a typed/composite op that writes, makes, reads or uses a credential, is not destructive and has no safe preview of its own",
		"a typed op marked `safe` that needs no approval, even when it writes.",
		"has its own safe preview gives a hash and never the params",
	} {
		if !strings.Contains(long, want) {
			t.Errorf("preview help must contain %q; got:\n%s", want, long)
		}
	}
	if strings.Contains(long, "PREVIEW_TYPED_WRITES") {
		t.Errorf("preview help must not mention retired PREVIEW_TYPED_WRITES:\n%s", long)
	}
}
