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

// Write writes data to path as a private file. The data goes to a new
// file in the same folder first, which then replaces path in one step.
// So a reader never sees half a file, and a file already at path is
// replaced as a whole, also its rights.
func Write(path string, data []byte) error {
	root, err := os.OpenRoot(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer func() { _ = root.Close() }()
	return WriteIn(root, filepath.Base(path), data)
}

// WriteIn is Write for a file inside root. name is relative to root,
// and every step stays inside it, also through a link on the disk.
func WriteIn(root *os.Root, name string, data []byte) (err error) {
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

// createTemp makes a private file with a new random name next to name.
func createTemp(root *os.Root, name string) (string, *os.File, error) {
	dir, base := filepath.Dir(name), filepath.Base(name)
	for range 10 {
		var suffix [8]byte
		if _, err := rand.Read(suffix[:]); err != nil {
			return "", nil, err
		}
		tmp := filepath.Join(dir, "."+base+"."+hex.EncodeToString(suffix[:]))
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
