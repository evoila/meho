// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package targets

import (
	"bytes"
	"context"
	"fmt"
	"regexp"
	"strings"

	"github.com/google/uuid"
	"github.com/spf13/cobra"
	"gopkg.in/yaml.v3"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/cmd/settings"
	"github.com/evoila/meho/cli/internal/output"
	"github.com/evoila/meho/cli/internal/privatefile"
)

// newExportCmd returns `meho targets export`. It takes the entries from
// the settings export instead of building them from the target list, so
// they are the entries of `meho settings export` by construction:
// explicit `extras`, top-level `version`, no server-managed fields, no
// `secret_ref` MEHO can work out from the name. `meho targets import`
// reads the result back. Like the settings export, it needs
// tenant_admin or platform_admin.
//
// Exit codes: 0 written, 1 --tenant is needed or wrong, 2 auth_expired,
// 3 unreachable, 4 unexpected, 5 insufficient_role.
func newExportCmd() *cobra.Command {
	var outFile, tenant, backplaneOverride string
	var jsonOut bool
	cmd := &cobra.Command{
		Use:   "export",
		Short: "Write the tenant's targets as a targets.yaml file",
		Long: "export writes `targets: [<entry>, ...]` to stdout, or to --out, in " +
			"exactly the entry shape of `spec.tenants[].targets` in the settings " +
			"file. `meho targets import` reads it back; a target's password is " +
			"never in it.\n\n" +
			"The tenant is your own, or the one this command works in: " +
			"$MEHO_TENANT, or the one set with `meho tenants use` for this " +
			"backplane. A platform_admin with neither, or with a tenant name " +
			"instead of an id, passes --tenant.",
		Args:          cobra.NoArgs,
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, _ []string) error {
			if err := privatefile.CheckOutFlag("--out", cmd.Flags().Changed("out"), outFile); err != nil {
				return output.RenderError(cmd.ErrOrStderr(), output.Usage(err.Error()), jsonOut)
			}
			backplaneURL, err := settings.ResolveBackplane(cmd, backplaneOverride, jsonOut)
			if err != nil {
				return err
			}
			ctx := cmd.Context()
			if tenant == "" {
				tenant = selectedTenantID(ctx)
			} else {
				// The header selects the tenant the request works in; it
				// must name the same tenant as tenant_id.
				ctx = api.WithTenant(ctx, tenant)
			}
			data, err := settings.Export(ctx, backplaneURL, tenant)
			if err != nil {
				return settings.RenderError(cmd, backplaneURL, err, jsonOut)
			}
			doc, failure := targetsDocument(data)
			if failure != nil {
				return output.RenderError(cmd.ErrOrStderr(), failure, jsonOut)
			}
			if outFile == "" {
				_, err := cmd.OutOrStdout().Write(doc)
				return err
			}
			if err := privatefile.Write(outFile, doc); err != nil {
				return output.RenderError(cmd.ErrOrStderr(),
					output.Unexpected(privatefile.StdoutHint(outFile, err, "--out")), jsonOut)
			}
			fmt.Fprintf(cmd.ErrOrStderr(), "Wrote %s.\n", outFile)
			return nil
		},
	}
	cmd.Flags().StringVar(&outFile, "out", "", "file to write (default: stdout)")
	cmd.Flags().StringVar(&tenant, "tenant", "", "tenant id (defaults to $MEHO_TENANT, then the one set with 'meho tenants use')")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "print errors as JSON; the file itself stays YAML")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL to export from (defaults to the URL recorded by 'meho login')")
	return cmd
}

// selectedTenantID is the tenant this command works in, the one the
// Meho-Tenant header carries: $MEHO_TENANT, or the stored choice when
// the command uses that choice's backplane. So the header and tenant_id
// never name different tenants.
//
// A name returns "": tenant_id takes only an id. The header still
// selects the tenant for a tenant_admin, and a platform_admin's export
// of several tenants stops at the --tenant question.
func selectedTenantID(ctx context.Context) string {
	tenant := api.TenantFrom(ctx)
	if _, err := uuid.Parse(tenant); err != nil {
		return ""
	}
	return tenant
}

// pyyamlNonText matches a plain value that the server's YAML writer
// (PyYAML's SafeDumper) reads as a number, a true/false value or null.
// It writes every other text value without quotes. The patterns are
// PyYAML's own int, float, bool and null patterns.
var pyyamlNonText = regexp.MustCompile(`^(?:` +
	`[-+]?0b[0-1_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)|[-+]?0x[0-9a-fA-F_]+|[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+` +
	`|[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?` +
	`|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)` +
	`|yes|Yes|YES|no|No|NO|true|True|TRUE|false|False|FALSE|on|On|ON|off|Off|OFF` +
	`|~|null|Null|NULL|)$`)

// keepTextAsText quotes each plain value that the server wrote as text
// but that the Go YAML reader would read as another kind of value. For
// example `0089` and `08` are text for the server and numbers for Go.
func keepTextAsText(node *yaml.Node) {
	if node.Kind == yaml.ScalarNode && node.Style == 0 && node.Tag != "!!str" &&
		!pyyamlNonText.MatchString(node.Value) {
		node.Tag = "!!str"
		node.Style = yaml.DoubleQuotedStyle
	}
	for _, child := range node.Content {
		keepTextAsText(child)
	}
}

// targetsDocument cuts `targets:` out of a settings file. It works on
// YAML nodes, so the key order and the quoting of `version: "8.0"`
// survive unchanged.
func targetsDocument(settingsFile []byte) ([]byte, *output.StructuredError) {
	var file struct {
		Spec struct {
			Tenants []struct {
				ID      string    `yaml:"id"`
				Targets yaml.Node `yaml:"targets"`
			} `yaml:"tenants"`
		} `yaml:"spec"`
	}
	if err := yaml.Unmarshal(settingsFile, &file); err != nil {
		return nil, output.Unexpected(fmt.Sprintf("parse the export: %v", err))
	}
	tenants := file.Spec.Tenants
	switch {
	case len(tenants) == 0:
		return nil, output.Unexpected("the export names no tenant")
	case len(tenants) > 1:
		ids := make([]string, len(tenants))
		for i, tenant := range tenants {
			ids[i] = tenant.ID
		}
		return nil, output.Usage("this export covers several tenants; pass --tenant with one of: " +
			strings.Join(ids, ", "))
	}
	keepTextAsText(&tenants[0].Targets)
	var doc bytes.Buffer
	encoder := yaml.NewEncoder(&doc)
	encoder.SetIndent(2)
	if err := encoder.Encode(map[string]*yaml.Node{"targets": &tenants[0].Targets}); err != nil {
		return nil, output.Unexpected(fmt.Sprintf("write the targets: %v", err))
	}
	return doc.Bytes(), nil
}
