// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package cmd

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/evoila/meho/cli/internal/auth"
	"github.com/evoila/meho/cli/internal/privatefile"
)

const loginConfigWarning = "warning: failed to persist backplane URL to config file: "

func loginConfigPath(t *testing.T) string {
	t.Helper()
	return filepath.Join(withTempXDG(t), "meho", "config.json")
}

// A config file that exists but cannot be read stays as it is: the
// login warns and does not write it, so its settings are kept.
func TestLoginKeepsAConfigFileItCannotRead(t *testing.T) {
	saved := []byte(`{"backplane_url": "https://a.example.test", "tenant": {"id": "t1", "name": "lab-a"}, "ca_file": "/ca.crt"}`)
	cases := []struct {
		name    string
		content []byte
		noRead  bool
	}{
		{"not JSON", saved[:40], false},
		{"no read right", saved, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if tc.noRead && runtime.GOOS == "windows" {
				t.Skip("mode 0000 does not stop a read on Windows")
			}
			if tc.noRead && os.Geteuid() == 0 {
				t.Skip("root can read a file with mode 0000")
			}
			path := loginConfigPath(t)
			if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(path, tc.content, 0o600); err != nil {
				t.Fatal(err)
			}
			if tc.noRead {
				if err := os.Chmod(path, 0); err != nil {
					t.Fatal(err)
				}
			}

			var out, warn bytes.Buffer
			saveLoginConfig(&out, &warn, "https://b.example.test", "")

			if !strings.HasPrefix(warn.String(), loginConfigWarning) || strings.Count(warn.String(), "\n") != 1 {
				t.Errorf("warning = %q; want one line that starts with %q", warn.String(), loginConfigWarning)
			}
			if out.Len() != 0 {
				t.Errorf("printed %q; want nothing", out.String())
			}
			if tc.noRead {
				if err := os.Chmod(path, 0o600); err != nil {
					t.Fatal(err)
				}
			}
			if after := readRaw(t, path); !bytes.Equal(tc.content, after) {
				t.Errorf("config file changed:\nbefore %s\nafter  %s", tc.content, after)
			}
		})
	}
}

// No config file yet: the login makes it, with the backplane URL and
// the CA file, and prints neither a warning nor a line.
func TestLoginCreatesAMissingConfigFile(t *testing.T) {
	path := loginConfigPath(t)
	var out, warn bytes.Buffer
	saveLoginConfig(&out, &warn, "https://b.example.test", "/ca.crt")

	if out.Len() != 0 || warn.Len() != 0 {
		t.Errorf("out = %q, warn = %q; want nothing", out.String(), warn.String())
	}
	cfg, err := auth.LoadConfigAt(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg != (auth.Config{BackplaneURL: "https://b.example.test", CAFile: "/ca.crt"}) {
		t.Errorf("config = %+v", cfg)
	}
}

// Two logins to two backplanes. Login 1 starts while the config file
// holds the first backplane. Before login 1 writes, login 2 saves the
// other backplane. Login 1 prints the line exactly when its own write
// changed the saved backplane, built from what login 2 left.
func TestLoginPrintsTheBackplaneLineOnlyForItsOwnChange(t *testing.T) {
	const a, b = "https://a.example.test", "https://b.example.test"
	cases := []struct {
		name, first, second, login1 string
		want                        string
	}{
		{"login 2 already saved the same backplane", a, b, b, ""},
		{"login 2 saved another backplane", a, b, a,
			"The saved backplane URL changes from " + b + " to " + a + ", for all profiles.\n"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			path := loginConfigPath(t)
			writeRawConfig(t, path, auth.Config{BackplaneURL: tc.first})

			// Hold the lock of the config file, as login 2 does while it
			// reads and writes.
			unlock, err := privatefile.Lock(path, time.Second)
			if err != nil {
				t.Fatal(err)
			}
			var out, warn bytes.Buffer
			done := make(chan struct{})
			go func() {
				defer close(done)
				saveLoginConfig(&out, &warn, tc.login1, "")
			}()
			// Give login 1 time to start and wait for the lock.
			time.Sleep(200 * time.Millisecond)
			writeRawConfig(t, path, auth.Config{BackplaneURL: tc.second})
			unlock()
			<-done

			if out.String() != tc.want {
				t.Errorf("login 1 printed %q; want %q", out.String(), tc.want)
			}
			if warn.Len() != 0 {
				t.Errorf("warning: %q", warn.String())
			}
			if got := savedConfig(t).BackplaneURL; got != tc.login1 {
				t.Errorf("saved backplane = %q; want %q", got, tc.login1)
			}
		})
	}
}

// When another meho command holds the lock of the config file for
// longer than the wait, the login warns, prints no line about the
// backplane, and leaves the file as it is. The token is already stored,
// so the login itself still ends with success.
func TestLoginThatCannotGetTheConfigLockWarnsAndKeepsTheFile(t *testing.T) {
	if testing.Short() {
		t.Skip("waits for the lock of the config file")
	}
	path := loginConfigPath(t)
	writeRawConfig(t, path, auth.Config{BackplaneURL: "https://a.example.test"})
	before := readRaw(t, path)
	unlock, err := privatefile.Lock(path, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer unlock()

	var out, warn bytes.Buffer
	saveLoginConfig(&out, &warn, "https://b.example.test", "")

	if !strings.HasPrefix(warn.String(), loginConfigWarning) || !strings.Contains(warn.String(), privatefile.ErrLocked.Error()) {
		t.Errorf("warning = %q; want %q with %q", warn.String(), loginConfigWarning, privatefile.ErrLocked)
	}
	if out.Len() != 0 {
		t.Errorf("printed %q; want nothing", out.String())
	}
	if after := readRaw(t, path); !bytes.Equal(before, after) {
		t.Errorf("config file changed:\nbefore %s\nafter  %s", before, after)
	}
}

func readRaw(t *testing.T, path string) []byte {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

// writeRawConfig writes cfg without the lock, for a test that holds it.
func writeRawConfig(t *testing.T, path string, cfg auth.Config) {
	t.Helper()
	data, err := json.Marshal(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatal(err)
	}
}
