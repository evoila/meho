// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package sessions

import (
	"encoding/json"
	"os"
	"regexp"
	"strings"
	"testing"
)

// keyRow is one row of testdata/private_key_spans.json. The server check
// runs the same rows (backend/tests/test_session_secret_check_key_spans.py).
// A server row has an END line with no BEGIN line, and want is the answer
// of the server check for its text as it is. In the rows "an END line with
// no BEGIN line" and "an END line with no BEGIN line after a whole key", the
// laptop sends that text as it is, and the server hides the text before the
// END line. In the row "an END line with no BEGIN line inside another key",
// that END line is in the block of the EC key: the laptop hides the block
// with it, so the server gets no END line with no BEGIN line in that upload.
type keyRow struct {
	Name       string   `json:"name"`
	ServerOnly bool     `json:"server_only"`
	Text       []string `json:"text"`
	Want       []string `json:"want"`
	HeldBack   bool     `json:"held_back"`
	Blocks     int      `json:"blocks"`
}

var keyToken = regexp.MustCompile(`\{(BEGIN|END)((?: [A-Z0-9]+)*)\}`)

// expandKeyRow builds the file of a row. The key lines are built here, so
// no file of the repo holds a whole key line.
func expandKeyRow(lines []string) string {
	text := strings.Join(lines, "\n") + "\n"
	text = strings.ReplaceAll(text, "{HIDDEN}", keyMarker)
	return keyToken.ReplaceAllString(text, "-----$1$2 PRIVATE KEY-----")
}

func TestCheckKeyBlocksSharedRows(t *testing.T) {
	raw, err := os.ReadFile("testdata/private_key_spans.json")
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Rows []keyRow `json:"rows"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Rows) == 0 {
		t.Fatal("no rows")
	}
	for _, row := range table.Rows {
		if row.ServerOnly {
			continue
		}
		t.Run(row.Name, func(t *testing.T) {
			got := checkFile([]byte(expandKeyRow(row.Text)))
			if want := expandKeyRow(row.Want); string(got.Content) != want {
				t.Fatalf("content\n got %q\nwant %q", got.Content, want)
			}
			if strings.Contains(string(got.Content), "keybody") {
				t.Fatalf("a key line is in %q", got.Content)
			}
			heldBack := len(got.Unsure) == 1 && got.Unsure[0] == reasonOpenKeyBlock
			if heldBack != row.HeldBack || (!row.HeldBack && len(got.Unsure) != 0) {
				t.Fatalf("unsure = %v, want held back %v", got.Unsure, row.HeldBack)
			}
			if got.Redactions != row.Blocks {
				t.Fatalf("redactions = %d, want %d", got.Redactions, row.Blocks)
			}
		})
	}
}

// The laptop hides an END line with no BEGIN line inside the block of
// another key together with that block.
func TestCheckKeyBlocksEndLineInsideAnotherKey(t *testing.T) {
	text := expandKeyRow([]string{"before", "{BEGIN EC}", "keybody-b1", "{END RSA}", "keybody-b2", "{END EC}", "after"})
	got := checkFile([]byte(text))
	if want := expandKeyRow([]string{"before", "{HIDDEN}", "after"}); string(got.Content) != want {
		t.Fatalf("content\n got %q\nwant %q", got.Content, want)
	}
	if len(got.Unsure) != 0 {
		t.Fatalf("unsure = %v, want none", got.Unsure)
	}
	if got.Redactions != 1 {
		t.Fatalf("redactions = %d, want 1", got.Redactions)
	}
}
