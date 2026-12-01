// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package auth

import (
	"errors"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/evoila/meho/cli/internal/privatefile"
)

// runTogether starts a and b at the same moment and waits for both.
func runTogether(t *testing.T, a, b func() error) {
	t.Helper()
	var wg sync.WaitGroup
	start := make(chan struct{})
	errs := make([]error, 2)
	for i, fn := range []func() error{a, b} {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			errs[i] = fn()
		}()
	}
	close(start)
	wg.Wait()
	for _, err := range errs {
		if err != nil {
			t.Fatal(err)
		}
	}
}

// holdLock takes the lock of path for the rest of the test and makes
// a waiting change give up after a short time.
func holdLock(t *testing.T, path string) {
	t.Helper()
	old := lockWait
	lockWait = 100 * time.Millisecond
	t.Cleanup(func() { lockWait = old })
	unlock, err := privatefile.Lock(path, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(unlock)
}

func TestTwoSavesAtTheSameTimeKeepBothLogins(t *testing.T) {
	path := filepath.Join(t.TempDir(), "meho", "credentials.json")
	// Two stores, as two meho commands each have their own.
	a, b := NewFileStoreAt(path), NewFileStoreAt(path)
	for round := range 50 {
		if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
			t.Fatal(err)
		}
		runTogether(t,
			func() error {
				return a.Save(DefaultService, "https://a.example.test", StoredToken{AccessToken: "token-a"})
			},
			func() error {
				return b.Save(DefaultService, "https://b.example.test", StoredToken{AccessToken: "token-b"})
			},
		)
		for _, user := range []string{"https://a.example.test", "https://b.example.test"} {
			if _, err := a.Load(DefaultService, user); err != nil {
				t.Fatalf("round %d: the login for %s is lost: %v", round, user, err)
			}
		}
	}
}

func TestSaveThatCannotGetTheLockStopsAndChangesNothing(t *testing.T) {
	path := filepath.Join(t.TempDir(), "credentials.json")
	store := NewFileStoreAt(path)
	if err := store.Save(DefaultService, "https://a.example.test", StoredToken{AccessToken: "token-a"}); err != nil {
		t.Fatal(err)
	}
	saved, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	holdLock(t, path)

	err = store.Save(DefaultService, "https://b.example.test", StoredToken{AccessToken: "token-b"})
	if !errors.Is(err, privatefile.ErrLocked) {
		t.Fatalf("Save while another command holds the lock returned %v, want ErrLocked", err)
	}
	if err := store.Delete(DefaultService, "https://a.example.test"); !errors.Is(err, privatefile.ErrLocked) {
		t.Fatalf("Delete while another command holds the lock returned %v, want ErrLocked", err)
	}
	after, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != string(saved) {
		t.Fatalf("the credentials file changed while the lock was held:\n%s", after)
	}
}

func TestTwoConfigChangesAtTheSameTimeKeepBoth(t *testing.T) {
	path := filepath.Join(t.TempDir(), "meho", "config.json")
	for round := range 50 {
		if err := SaveConfigAt(path, Config{BackplaneURL: "https://meho.example.test"}); err != nil {
			t.Fatal(err)
		}
		runTogether(t,
			func() error {
				return UpdateConfigAt(path, func(prev Config, err error) (Config, error) {
					prev.Tenant = &Tenant{ID: "t-1", Name: "lab-a"}
					return prev, err
				})
			},
			func() error {
				return UpdateConfigAt(path, func(prev Config, err error) (Config, error) {
					prev.CAFile = "/etc/meho/ca.pem"
					return prev, err
				})
			},
		)
		got, err := LoadConfigAt(path)
		if err != nil {
			t.Fatal(err)
		}
		if got.Tenant == nil || got.CAFile == "" {
			t.Fatalf("round %d: a change is lost: %+v", round, got)
		}
	}
}

func TestConfigChangeThatCannotGetTheLockStopsAndChangesNothing(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	if err := SaveConfigAt(path, Config{BackplaneURL: "https://meho.example.test"}); err != nil {
		t.Fatal(err)
	}
	holdLock(t, path)

	called := false
	err := UpdateConfigAt(path, func(prev Config, err error) (Config, error) {
		called = true
		return prev, err
	})
	if !errors.Is(err, privatefile.ErrLocked) || called {
		t.Fatalf("UpdateConfigAt while another command holds the lock returned %v (change ran: %v), want ErrLocked", err, called)
	}
	if err := SaveConfigAt(path, Config{BackplaneURL: "https://other.example.test"}); !errors.Is(err, privatefile.ErrLocked) {
		t.Fatalf("SaveConfigAt while another command holds the lock returned %v, want ErrLocked", err)
	}
	got, err := LoadConfigAt(path)
	if err != nil || got.BackplaneURL != "https://meho.example.test" {
		t.Fatalf("the config changed while the lock was held: %+v (%v)", got, err)
	}
}

func TestUpdateConfigKeepsTheFileWhenTheChangeFails(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	if err := SaveConfigAt(path, Config{BackplaneURL: "https://meho.example.test"}); err != nil {
		t.Fatal(err)
	}
	stop := errors.New("stop")
	if err := UpdateConfigAt(path, func(Config, error) (Config, error) { return Config{}, stop }); !errors.Is(err, stop) {
		t.Fatalf("UpdateConfigAt returned %v, want the error of the change", err)
	}
	got, err := LoadConfigAt(path)
	if err != nil || got.BackplaneURL != "https://meho.example.test" {
		t.Fatalf("the config changed after a failed change: %+v (%v)", got, err)
	}
}

func TestUpdateConfigOfAMissingFileGetsNotFound(t *testing.T) {
	path := filepath.Join(t.TempDir(), "meho", "config.json")
	err := UpdateConfigAt(path, func(prev Config, err error) (Config, error) {
		if !errors.Is(err, ErrConfigNotFound) || prev != (Config{}) {
			t.Errorf("change got %+v, %v; want a zero Config and ErrConfigNotFound", prev, err)
		}
		return Config{BackplaneURL: "https://meho.example.test"}, nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if got, err := LoadConfigAt(path); err != nil || got.BackplaneURL != "https://meho.example.test" {
		t.Fatalf("config = %+v (%v)", got, err)
	}
}
