// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

//go:build !windows

package sessions

import (
	"os"
	"path/filepath"
	"testing"
)

func TestWriteReceiptGivesMode0600(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, receiptFile)
	if err := os.WriteFile(path, []byte("{}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	want := receipt{SessionID: "s1", Project: "p", State: "closed", Backplane: "https://backplane.example", Tenant: "t1"}
	if err := writeReceipt(dir, want); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if perm := info.Mode().Perm(); perm != 0o600 {
		t.Fatalf("receipt mode is %o, want 600", perm)
	}
	got := loadReceipt(dir)
	if got == nil || got.SessionID != want.SessionID || got.Tenant != want.Tenant || got.Backplane != want.Backplane {
		t.Fatalf("loadReceipt gave %+v, want the written receipt", got)
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 {
		t.Fatalf("folder holds %d entries, want only the receipt", len(entries))
	}
}
