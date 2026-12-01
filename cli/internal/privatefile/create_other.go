// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

//go:build !windows

package privatefile

import "os"

// createOwnerOnlyFile makes the file with mode 0600. The Chmod sets the
// mode exactly, whatever the umask of the process is.
func createOwnerOnlyFile(root *os.Root, name string) (*os.File, error) {
	f, err := root.OpenFile(name, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return nil, err
	}
	if err := f.Chmod(0o600); err != nil {
		_ = f.Close()
		_ = root.Remove(name)
		return nil, err
	}
	return f, nil
}
