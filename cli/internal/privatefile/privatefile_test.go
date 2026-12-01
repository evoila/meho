// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package privatefile

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// onlyEntry fails the test unless dir holds exactly the file name.
func onlyEntry(t *testing.T, dir, name string) {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 || entries[0].Name() != name {
		var names []string
		for _, e := range entries {
			names = append(names, e.Name())
		}
		t.Fatalf("folder holds %v, want only %s", names, name)
	}
}

func TestWriteMakesTheFileWithTheData(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "token.json")
	if err := Write(path, []byte("secret")); err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "secret" {
		t.Fatalf("file holds %q, want %q", got, "secret")
	}
	onlyEntry(t, dir, "token.json")
}

func TestWriteTakesAFileNameOf255Bytes(t *testing.T) {
	dir := t.TempDir()
	name := strings.Repeat("s", 250) + ".json"
	path := filepath.Join(dir, name)
	if err := Write(path, []byte("secret")); err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "secret" {
		t.Fatalf("file holds %q, want %q", got, "secret")
	}
	onlyEntry(t, dir, name)
}

func TestWriteFailsForAPathThatEndsWithASeparator(t *testing.T) {
	parent := t.TempDir()
	dir := filepath.Join(parent, "out")
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	inner := filepath.Join(dir, "out")
	if err := os.WriteFile(inner, []byte("old"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := Write(dir+string(filepath.Separator), []byte("new")); err == nil {
		t.Fatal("Write to a path that ends with a separator returned no error")
	}
	got, err := os.ReadFile(inner)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "old" {
		t.Fatalf("the file in the folder holds %q, want it unchanged", got)
	}
	onlyEntry(t, dir, "out")
	if err := Write("", []byte("new")); err == nil {
		t.Fatal("Write to an empty path returned no error")
	}
}

func TestWriteReplacesAnExistingFile(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "config.json")
	if err := os.WriteFile(path, []byte("old and longer"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := Write(path, []byte("new")); err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "new" {
		t.Fatalf("file holds %q, want %q", got, "new")
	}
	onlyEntry(t, dir, "config.json")
}

func TestWriteFailsWhenTheFolderIsMissing(t *testing.T) {
	path := filepath.Join(t.TempDir(), "missing", "token.json")
	if err := Write(path, []byte("secret")); err == nil {
		t.Fatal("Write into a missing folder returned no error")
	}
}

func TestWriteInKeepsTheFileInsideTheRoot(t *testing.T) {
	parent := t.TempDir()
	dir := filepath.Join(parent, "out")
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = root.Close() }()
	if err := WriteIn(root, filepath.Join("..", "escaped.txt"), []byte("x")); err == nil {
		t.Fatal("WriteIn wrote a name outside the root without an error")
	}
	if _, err := os.Stat(filepath.Join(parent, "escaped.txt")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("a file outside the root exists: %v", err)
	}
	if err := os.MkdirAll(filepath.Join(dir, "sub"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := WriteIn(root, filepath.Join("sub", "notes.md"), []byte("notes")); err != nil {
		t.Fatal(err)
	}
	onlyEntry(t, filepath.Join(dir, "sub"), "notes.md")
}

func TestWriteFailsAndLeavesNoFileWhenTheRightsCannotBeSet(t *testing.T) {
	failure := errors.New("the system refused the rights")
	saved := createOwnerOnly
	createOwnerOnly = func(*os.Root, string) (*os.File, error) { return nil, failure }
	t.Cleanup(func() { createOwnerOnly = saved })

	dir := t.TempDir()
	path := filepath.Join(dir, "token.json")
	if err := Write(path, []byte("secret")); !errors.Is(err, failure) {
		t.Fatalf("Write returned %v, want the failure of the rights call", err)
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 0 {
		t.Fatalf("folder holds %d entries after a failed write, want none", len(entries))
	}

	if err := os.WriteFile(path, []byte("old"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := Write(path, []byte("new")); !errors.Is(err, failure) {
		t.Fatalf("Write returned %v, want the failure of the rights call", err)
	}
	got, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "old" {
		t.Fatalf("a failed write changed the existing file to %q", got)
	}
	onlyEntry(t, dir, "token.json")
}
