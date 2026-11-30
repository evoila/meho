// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

//go:build !windows

package privatefile

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

func TestWriteGivesMode0600(t *testing.T) {
	// A loose umask must not widen the mode, and a strict one must not
	// narrow it below 0600.
	for _, mask := range []int{0o000, 0o277} {
		path := filepath.Join(t.TempDir(), "token.json")
		if err := os.WriteFile(path, []byte("old"), 0o644); err != nil {
			t.Fatal(err)
		}
		old := syscall.Umask(mask)
		err := Write(path, []byte("secret"))
		syscall.Umask(old)
		if err != nil {
			t.Fatal(err)
		}
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		if perm := info.Mode().Perm(); perm != 0o600 {
			t.Fatalf("umask %o: file mode is %o, want 600", mask, perm)
		}
	}
}

func TestWriteRefusesAPathThatIsNotARegularFile(t *testing.T) {
	dir := t.TempDir()
	pipe := filepath.Join(dir, "export.json")
	if err := syscall.Mkfifo(pipe, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := Write(pipe, []byte("secret")); !errors.Is(err, ErrNotRegularFile) {
		t.Fatalf("Write to a named pipe returned %v, want ErrNotRegularFile", err)
	}
	info, err := os.Lstat(pipe)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode()&fs.ModeNamedPipe == 0 {
		t.Fatalf("the path is %v after the write, want a named pipe", info.Mode())
	}
	onlyEntry(t, dir, "export.json")

	const device = "/dev/null"
	first, err := os.Lstat(device)
	if err != nil {
		t.Fatal(err)
	}
	err = Write(device, []byte("secret"))
	if !errors.Is(err, ErrNotRegularFile) {
		t.Fatalf("Write to %s returned %v, want ErrNotRegularFile", device, err)
	}
	if hint := StdoutHint(device, err, "--out"); !strings.Contains(hint, device) ||
		!strings.Contains(hint, "leave out --out") {
		t.Fatalf("the message %q does not name the path and the flag", hint)
	}
	after, err := os.Lstat(device)
	if err != nil {
		t.Fatal(err)
	}
	if after.Mode()&fs.ModeDevice == 0 || !os.SameFile(first, after) {
		t.Fatalf("%s is %v after the write, want the same device", device, after.Mode())
	}
}

func TestWriteRefusesALinkToADevice(t *testing.T) {
	link := filepath.Join(t.TempDir(), "export.json")
	if err := os.Symlink("/dev/null", link); err != nil {
		t.Fatal(err)
	}
	if err := Write(link, []byte("secret")); !errors.Is(err, ErrNotRegularFile) {
		t.Fatalf("Write to a link to a device returned %v, want ErrNotRegularFile", err)
	}
	info, err := os.Lstat(link)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode()&fs.ModeSymlink == 0 {
		t.Fatalf("the path is %v after the write, want a link", info.Mode())
	}
}
