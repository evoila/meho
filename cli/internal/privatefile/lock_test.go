// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package privatefile

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

func TestLockLetsOneHolderAtATime(t *testing.T) {
	path := filepath.Join(t.TempDir(), "credentials.json")
	unlock, err := Lock(path, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	start := time.Now()
	if _, err := Lock(path, 100*time.Millisecond); !errors.Is(err, ErrLocked) {
		t.Fatalf("a second Lock returned %v, want ErrLocked", err)
	}
	if waited := time.Since(start); waited < 100*time.Millisecond {
		t.Fatalf("a second Lock gave up after %s, want it to wait 100ms", waited)
	}
	unlock()
	again, err := Lock(path, time.Second)
	if err != nil {
		t.Fatalf("Lock after the first holder gave it back: %v", err)
	}
	again()
}

func TestLockWaitsUntilTheHolderGivesItBack(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	unlock, err := Lock(path, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		time.Sleep(100 * time.Millisecond)
		unlock()
	}()
	second, err := Lock(path, 5*time.Second)
	if err != nil {
		t.Fatalf("Lock while the holder gives it back: %v", err)
	}
	second()
}

// heldAndExited is the exit code of the helper process that took a lock.
const heldAndExited = 42

// TestLockOfAnEndedProcessDoesNotBlock starts this test binary again as
// a helper that takes the lock and exits without giving it back.
func TestLockOfAnEndedProcessDoesNotBlock(t *testing.T) {
	if path := os.Getenv("MEHO_PRIVATEFILE_LOCK_AND_EXIT"); path != "" {
		if _, err := Lock(path, time.Second); err != nil {
			os.Exit(3)
		}
		// A code no plain test run gives, so the parent knows the
		// helper took the lock.
		os.Exit(heldAndExited)
	}
	path := filepath.Join(t.TempDir(), "credentials.json")
	cmd := exec.Command(os.Args[0], "-test.run=^TestLockOfAnEndedProcessDoesNotBlock$")
	cmd.Env = append(os.Environ(), "MEHO_PRIVATEFILE_LOCK_AND_EXIT="+path)
	out, err := cmd.CombinedOutput()
	var exitErr *exec.ExitError
	if !errors.As(err, &exitErr) || exitErr.ExitCode() != heldAndExited {
		t.Fatalf("the helper did not take the lock and exit: %v\n%s", err, out)
	}
	unlock, err := Lock(path, time.Second)
	if err != nil {
		t.Fatalf("Lock after the holder ended: %v", err)
	}
	unlock()
}
