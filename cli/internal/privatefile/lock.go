// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package privatefile

import (
	"errors"
	"fmt"
	"time"
)

// ErrLocked is the error of Lock when another process holds the lock
// for the whole wait.
var ErrLocked = errors.New("another meho command is changing this file")

// lockRetry is the pause between two tries to get a lock.
const lockRetry = 20 * time.Millisecond

// Lock takes the lock of the file at path, so that two meho commands
// do not read, change and write that file at the same time. A command
// takes the lock before it reads the file and gives it back after the
// new file is in place.
//
// The lock is on a lock file next to path: path + ".lock". It holds no
// data, and Lock makes it with owner-only rights when it is missing.
// The lock is flock on Linux and macOS and LockFileEx on Windows. Both
// end when the process ends, so a lock of a process that stopped does
// not block the next command.
//
// When another process holds the lock, Lock tries again until wait is
// over and then returns an error that wraps ErrLocked. On success it
// returns the function that gives the lock back.
func Lock(path string, wait time.Duration) (unlock func(), err error) {
	lockPath := path + ".lock"
	f, err := openLockFile(lockPath)
	if err != nil {
		return nil, fmt.Errorf("open the lock file %s: %w", lockPath, err)
	}
	deadline := time.Now().Add(wait)
	for {
		held, err := tryLock(f)
		if err != nil {
			_ = f.Close()
			return nil, fmt.Errorf("lock %s: %w", lockPath, err)
		}
		if held {
			return func() {
				_ = unlockFile(f)
				_ = f.Close()
			}, nil
		}
		if !time.Now().Before(deadline) {
			_ = f.Close()
			return nil, fmt.Errorf("%s: %w (waited %s); try again when it is done", path, ErrLocked, wait)
		}
		time.Sleep(lockRetry)
	}
}
