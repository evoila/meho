// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package tenants

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/google/uuid"
	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/auth"
	"github.com/evoila/meho/cli/internal/output"
)

// The command read the config with backplane A. Before it writes the
// chosen tenant, another login saves backplane B. The command stops
// with an error, and the config file stays as the other login left it.
func TestTenantsUseStopsWhenTheBackplaneChangedWhileItRan(t *testing.T) {
	xdg := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", xdg)
	t.Setenv(api.TenantEnv, "")
	const a, b = "https://a.example.test", "https://b.example.test"
	path := filepath.Join(xdg, "meho", "config.json")
	if err := auth.SaveConfigAt(path, auth.Config{BackplaneURL: b}); err != nil {
		t.Fatal(err)
	}
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}

	cmd := &cobra.Command{Use: "use"}
	var stdout, stderr bytes.Buffer
	cmd.SetOut(&stdout)
	cmd.SetErr(&stderr)
	tenants := []api.TenantEntry{{TenantId: uuid.New(), Name: "lab-a", TenantRole: api.TenantRoleOperator}}
	err = chooseTenant(cmd, auth.Config{BackplaneURL: a}, a, tenants, "lab-a", false)

	if err == nil {
		t.Fatal("want an error when the backplane changed while the command ran")
	}
	want := "the backplane of your last login changed to " + b + " while this command ran; run it again"
	if !strings.Contains(stderr.String(), want) {
		t.Errorf("stderr = %q; want it to contain %q", stderr.String(), want)
	}
	if stdout.Len() != 0 {
		t.Errorf("stdout = %q; want nothing", stdout.String())
	}
	after, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(before, after) {
		t.Errorf("config file changed:\nbefore %s\nafter  %s", before, after)
	}
}

// A config file that is not valid JSON stays as it is after
// `meho login`, so the hint says to fix or delete it first.
func TestTenantsUseHintForAnUnreadableConfigSaysFixOrDelete(t *testing.T) {
	xdg := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", xdg)
	path := filepath.Join(xdg, "meho", "config.json")
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("{not json"), 0o600); err != nil {
		t.Fatal(err)
	}
	_, readErr := auth.LoadConfig()
	if readErr == nil {
		t.Fatal("LoadConfig read a config file that is not valid JSON")
	}

	const url = "https://a.example.test"
	got := configReadError(readErr, url)
	if got.Code != output.ErrCodeAuthExpired {
		t.Fatalf("error code = %q, want %q", got.Code, output.ErrCodeAuthExpired)
	}
	for _, want := range []string{"fix or delete the file", "`meho login " + url + "`", readErr.Error()} {
		if !strings.Contains(got.Error(), want) {
			t.Errorf("hint %q does not hold %q", got.Error(), want)
		}
	}
}

// A plain `meho tenants use lab-a` reads the backplane URL from the
// config file. When that file is not valid JSON, the error keeps its
// code and says to fix or delete the file, then run `meho login`.
func TestTenantsUseWithoutBackplaneGivesTheRepairHintForAnUnreadableConfig(t *testing.T) {
	xdg := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", xdg)
	path := filepath.Join(xdg, "meho", "config.json")
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(`{"backplane_url": "https://a.exa`), 0o600); err != nil {
		t.Fatal(err)
	}

	cmd := newUseCmd()
	var stdout, stderr bytes.Buffer
	cmd.SetOut(&stdout)
	cmd.SetErr(&stderr)
	cmd.SetArgs([]string{"lab-a", "--json"})
	if err := cmd.Execute(); err == nil {
		t.Fatal("want an error for a config file that is not valid JSON")
	}

	var got struct {
		Error  string `json:"error"`
		Detail string `json:"detail"`
	}
	if err := json.Unmarshal(stderr.Bytes(), &got); err != nil {
		t.Fatalf("stderr %q is not a JSON error: %v", stderr.String(), err)
	}
	if got.Error != output.ErrCodeUnexpected {
		t.Errorf("error code = %q, want %q", got.Error, output.ErrCodeUnexpected)
	}
	for _, want := range []string{"parse config", "fix or delete the file", "`meho login "} {
		if !strings.Contains(got.Detail, want) {
			t.Errorf("error detail %q does not hold %q", got.Detail, want)
		}
	}
}

// A missing config file needs only a login, so the hint names only
// `meho login` and says nothing about fixing or deleting a file.
func TestTenantsUseHintForAMissingConfigNamesOnlyLogin(t *testing.T) {
	const url = "https://a.example.test"
	got := configReadError(auth.ErrConfigNotFound, url)
	if got.Code != output.ErrCodeAuthExpired {
		t.Fatalf("error code = %q, want %q", got.Code, output.ErrCodeAuthExpired)
	}
	if strings.Contains(got.Error(), "fix or delete the file") {
		t.Errorf("hint %q tells the person to fix or delete a file that does not exist", got.Error())
	}
	if want := "`meho login " + url + "`"; !strings.Contains(got.Error(), want) {
		t.Errorf("hint %q does not hold %q", got.Error(), want)
	}
}
