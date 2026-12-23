// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

// Package privatefile writes files that only the person who runs meho
// may read or change. Every private file of the command line goes
// through Write or WriteIn: the login token file, the config file and
// exported files that name hosts or policies.
//
// On Linux and macOS the file has mode 0600. On Windows the file gets
// one access entry, full rights for the current user, and it takes no
// rights from its folder. The rights are set when the file is made,
// before any data is in it. If they cannot be set, the write fails and
// no file is left behind.
package privatefile

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
)

// createOwnerOnly makes a new, empty file at name inside root that only
// the current user may open. It fails with fs.ErrExist when name is
// already there. Tests replace it to check how Write handles a failure.
var createOwnerOnly = createOwnerOnlyFile

// ErrNotRegularFile is the error of a write to a path that exists and is
// neither a regular file nor a link, for example a named pipe or a device.
var ErrNotRegularFile = errors.New("the path must be a regular file")

// Write writes data to path as a private file. The data goes to a new
// file in the same folder first, which then replaces path in one step.
// So a reader never sees half a file, and a file already at path is
// replaced as a whole, also its rights. path must name a file: an empty
// path, or one that ends with a separator, gives an error.
func Write(path string, data []byte) error {
	dir, name := filepath.Split(path)
	if name == "" || name == "." || name == ".." {
		return fmt.Errorf("write %q: the path must name a file", path)
	}
	// A link is followed here, so a link to a device or a named pipe
	// gives the same error as the device or the pipe itself. The write
	// goes on after a failed check only when nothing is at the target.
	// Any other failure, for example a target in a folder that may not
	// be searched, stops the write.
	fi, serr := os.Stat(path)
	switch {
	case serr == nil && !fi.Mode().IsRegular():
		return fmt.Errorf("write %s: %w", path, ErrNotRegularFile)
	case serr != nil && !errors.Is(serr, fs.ErrNotExist):
		return fmt.Errorf("write %s: check the path: %w", path, serr)
	}
	if dir == "" {
		dir = "."
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return err
	}
	defer func() { _ = root.Close() }()
	return writeIn(root, name, path, data)
}

// WriteIn is Write for a file inside root. name is relative to root,
// and every step stays inside it, also through a link on the disk.
func WriteIn(root *os.Root, name string, data []byte) error {
	return writeIn(root, name, name, data)
}

// writeIn writes the file. shown is the path that error texts name.
func writeIn(root *os.Root, name, shown string, data []byte) (err error) {
	// A link at name is replaced by the new file. Any other kind of file
	// that is not a regular file stays as it is.
	if fi, lerr := root.Lstat(name); lerr == nil && !fi.Mode().IsRegular() && fi.Mode()&fs.ModeSymlink == 0 {
		return fmt.Errorf("write %s: %w", shown, ErrNotRegularFile)
	}
	tmp, f, err := createTemp(root, name)
	if err != nil {
		return err
	}
	defer func() {
		if err != nil {
			_ = f.Close()
			_ = root.Remove(tmp)
		}
	}()
	if _, err = f.Write(data); err != nil {
		return err
	}
	if err = f.Sync(); err != nil {
		return err
	}
	if err = f.Close(); err != nil {
		return err
	}
	return root.Rename(tmp, name)
}

// StdoutHint is the error text of a failed Write of path, for a command
// that prints the file to standard output when flag is left out.
func StdoutHint(path string, err error, flag string) string {
	if errors.Is(err, ErrNotRegularFile) {
		return fmt.Sprintf("%v; leave out %s to print the file to standard output", err, flag)
	}
	return fmt.Sprintf("write %s: %v", path, err)
}

// CheckOutFlag refuses a file flag that is given with an empty value,
// for example --out "$REPORT" with REPORT not set. Only a command without
// the flag prints the file to standard output. given says whether the
// flag is on the command line.
func CheckOutFlag(flag string, given bool, path string) error {
	if given && path == "" {
		return fmt.Errorf("%s is empty: name a file, or leave out %s to print the file to standard output", flag, flag)
	}
	return nil
}

// createTemp makes a private file in the folder of name. Its name is
// ".meho-" and 16 random hex characters, so it is short whatever the
// length of name is.
func createTemp(root *os.Root, name string) (string, *os.File, error) {
	dir := filepath.Dir(name)
	for range 10 {
		var suffix [8]byte
		if _, err := rand.Read(suffix[:]); err != nil {
			return "", nil, err
		}
		tmp := filepath.Join(dir, ".meho-"+hex.EncodeToString(suffix[:]))
		f, err := createOwnerOnly(root, tmp)
		if errors.Is(err, fs.ErrExist) {
			continue
		}
		if err != nil {
			return "", nil, fmt.Errorf("make the private file %s: %w", tmp, err)
		}
		return tmp, f, nil
	}
	return "", nil, fmt.Errorf("make a private file next to %s: no free name found", name)
}
