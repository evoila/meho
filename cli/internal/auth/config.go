// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package auth

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"

	"github.com/evoila/meho/cli/internal/privatefile"
)

// Config is the unauthenticated companion to StoredToken: it
// captures the operator's preferred backplane URL so subcommands
// (meho status, meho version, future ops) can recover it without
// asking the operator to re-type it on every invocation. The
// credentials store can't fill this role on its own — its
// (service, user) addressing requires the URL as the lookup key,
// which is exactly what we don't have at status time.
//
// The file is unprivileged on purpose: it carries no secrets, only
// a URL. Mode 0600 anyway because $XDG_CONFIG_HOME/meho/ as a
// whole holds the credentials.json sibling, and mixing modes in
// the same directory invites confusion.
type Config struct {
	// BackplaneURL is the canonical address of the backplane the
	// operator most recently authenticated against. Written by
	// `meho login` at the end of a successful flow.
	BackplaneURL string `json:"backplane_url"`
	// Tenant is the tenant chosen with `meho tenants use` for this
	// backplane, or nil. The CLI sends its ID in the Meho-Tenant
	// header on every call. A login in one tenant needs none.
	Tenant *Tenant `json:"tenant,omitempty"`
	// CAFile is the absolute path `meho login --ca-file` trusted for
	// BackplaneURL. A later command against that backplane trusts it
	// too, or it would fail on the same certificate. A command against
	// any other backplane does not.
	CAFile string `json:"ca_file,omitempty"`
}

// Tenant names one tenant of the person: the ID the CLI sends, and
// the name it shows.
type Tenant struct {
	ID   string `json:"id"`
	Name string `json:"name"`
}

// ErrConfigNotFound is returned by LoadConfig when the operator
// has never run `meho login`. Callers errors.Is against it to
// distinguish "first-time user" from a real I/O failure.
var ErrConfigNotFound = errors.New("meho: no config file")

// ConfigPath returns the canonical config path:
// $XDG_CONFIG_HOME/meho/config.json (or $HOME/.config/meho/...).
// Lives next to credentials.json so the two files share a parent
// directory operators can `chmod -R 0700` in one shot.
func ConfigPath() (string, error) {
	if xdg := os.Getenv("XDG_CONFIG_HOME"); xdg != "" {
		return filepath.Join(xdg, "meho", "config.json"), nil
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", fmt.Errorf("meho: locate home dir: %w", err)
	}
	return filepath.Join(home, ".config", "meho", "config.json"), nil
}

// LoadConfig reads the operator's preferred backplane URL from
// disk. Returns ErrConfigNotFound when the file doesn't exist;
// other I/O / parse errors propagate verbatim.
//
// LoadConfigAt is the test-friendly sibling — it takes the path
// directly so unit tests can swap in a tmpdir without touching
// XDG_CONFIG_HOME or HOME.
func LoadConfig() (Config, error) {
	path, err := ConfigPath()
	if err != nil {
		return Config{}, err
	}
	return LoadConfigAt(path)
}

// LoadConfigAt loads the config from a specific path. Hoisted into
// its own function for the same reason auth.NewFileStoreAt is:
// tests need a way to point the loader at a tmpdir without
// stomping over real operator state.
func LoadConfigAt(path string) (Config, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return Config{}, ErrConfigNotFound
		}
		return Config{}, fmt.Errorf("meho: read config: %w", err)
	}
	var cfg Config
	if err := json.Unmarshal(data, &cfg); err != nil {
		return Config{}, fmt.Errorf("meho: parse config: %w", err)
	}
	return cfg, nil
}

// SaveConfig writes the config atomically (tmpfile + rename) so a
// crashed `meho login` can't truncate a previously good config.
// The file is owner-only (privatefile: mode 0600, and on Windows an
// access list for the current user only) because the file shares its parent directory with the
// credentials.json (which is mandatorily 0600); mixing modes
// within $XDG_CONFIG_HOME/meho/ would be a footgun. The parent
// directory is 0700 — same posture credentials.json enforces.
func SaveConfig(cfg Config) error {
	path, err := ConfigPath()
	if err != nil {
		return err
	}
	return SaveConfigAt(path, cfg)
}

// SaveConfigAt is the path-explicit sibling. It holds the lock of the
// file while it writes.
func SaveConfigAt(path string, cfg Config) error {
	return withConfigLock(path, func() error { return writeConfig(path, cfg) })
}

// UpdateConfig changes the config file under its lock. See
// UpdateConfigAt.
func UpdateConfig(change func(prev Config, loadErr error) (Config, error)) error {
	path, err := ConfigPath()
	if err != nil {
		return err
	}
	return UpdateConfigAt(path, change)
}

// UpdateConfigAt reads the config at path, passes it to change, and
// writes what change returns. It holds the lock of the file from the
// read to the write, so two meho commands that change the config at the
// same time both keep their change. change gets the error of the read:
// ErrConfigNotFound for a missing file, with a zero Config. When change
// returns an error, the file stays as it is and UpdateConfigAt returns
// that error.
func UpdateConfigAt(path string, change func(prev Config, loadErr error) (Config, error)) error {
	return withConfigLock(path, func() error {
		cfg, err := change(LoadConfigAt(path))
		if err != nil {
			return err
		}
		return writeConfig(path, cfg)
	})
}

// withConfigLock makes the folder of path and runs fn while it holds
// the lock of the config file.
func withConfigLock(path string, fn func() error) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return fmt.Errorf("meho: create config dir: %w", err)
	}
	unlock, err := privatefile.Lock(path, lockWait)
	if err != nil {
		return fmt.Errorf("meho: lock config: %w", err)
	}
	defer unlock()
	return fn()
}

// writeConfig writes cfg to path. The caller holds the lock of the file.
func writeConfig(path string, cfg Config) error {
	data, err := json.MarshalIndent(cfg, "", "  ")
	if err != nil {
		return fmt.Errorf("meho: marshal config: %w", err)
	}
	if err := privatefile.Write(path, data); err != nil {
		return fmt.Errorf("meho: write config: %w", err)
	}
	return nil
}
