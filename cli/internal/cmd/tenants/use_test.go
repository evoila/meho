// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package tenants

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/google/uuid"
	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/auth"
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
