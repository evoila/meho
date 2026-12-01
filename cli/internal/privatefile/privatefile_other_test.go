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
	"time"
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

func TestLockFileHasMode0600(t *testing.T) {
	path := filepath.Join(t.TempDir(), "credentials.json")
	old := syscall.Umask(0)
	unlock, err := Lock(path, time.Second)
	syscall.Umask(old)
	if err != nil {
		t.Fatal(err)
	}
	defer unlock()
	info, err := os.Lstat(path + ".lock")
	if err != nil {
		t.Fatal(err)
	}
	if perm := info.Mode().Perm(); !info.Mode().IsRegular() || perm != 0o600 {
		t.Fatalf("the lock file is %v, want a regular file with mode 600", info.Mode())
	}
}

// A lock file with a second name is refused, and the other file keeps
// its rights.
func TestLockRefusesALockFileWithASecondNameAndKeepsItsRights(t *testing.T) {
	dir := t.TempDir()
	other := filepath.Join(dir, "tool")
	if err := os.WriteFile(other, []byte("#!/bin/sh\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(other, 0o755); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "credentials.json")
	if err := os.Link(other, path+".lock"); err != nil {
		t.Fatal(err)
	}
	if _, err := Lock(path, time.Second); !errors.Is(err, ErrNotRegularFile) {
		t.Fatalf("Lock on a lock file with a second name returned %v, want ErrNotRegularFile", err)
	}
	info, err := os.Stat(other)
	if err != nil {
		t.Fatal(err)
	}
	if perm := info.Mode().Perm(); perm != 0o755 {
		t.Fatalf("the other file has mode %o after Lock, want 755", perm)
	}
}

func TestLockDoesNotFollowALink(t *testing.T) {
	dir := t.TempDir()
	target := filepath.Join(dir, "elsewhere")
	path := filepath.Join(dir, "credentials.json")
	if err := os.Symlink(target, path+".lock"); err != nil {
		t.Fatal(err)
	}
	if _, err := Lock(path, time.Second); err == nil {
		t.Fatal("Lock through a link at the lock file returned no error")
	}
	if _, err := os.Lstat(target); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the link target was made: %v", err)
	}
}

func TestWriteStopsWhenTheLinkTargetCannotBeChecked(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root may search every folder")
	}
	dir := t.TempDir()
	hidden := filepath.Join(dir, "hidden")
	if err := os.Mkdir(hidden, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := syscall.Mkfifo(filepath.Join(hidden, "pipe"), 0o600); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(dir, "export.json")
	if err := os.Symlink(filepath.Join(hidden, "pipe"), link); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(hidden, 0o600); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(hidden, 0o700) })

	err := Write(link, []byte("secret"))
	if err == nil || !errors.Is(err, fs.ErrPermission) {
		t.Fatalf("Write through a link into a folder with no search right returned %v, want a permission error", err)
	}
	info, err := os.Lstat(link)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode()&fs.ModeSymlink == 0 {
		t.Fatalf("the path is %v after the write, want the link", info.Mode())
	}
	if entries, err := os.ReadDir(dir); err != nil || len(entries) != 2 {
		t.Fatalf("the folder holds %v (%v), want only the link and the folder", entries, err)
	}
}
