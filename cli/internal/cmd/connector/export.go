// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"os"

	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/output"
)

// newExportCmd returns the `meho connector export` command.
//
// CLI shape:
//
//	meho connector export <connector_id> [-o file] [--prefer tenant|builtin|legacy] [--backplane <url>]
//
// Hits GET /api/v1/connectors/<connector_id>/setup-file and writes the
// file as the backplane sent it, byte for byte. Operator role suffices.
func newExportCmd() *cobra.Command {
	var (
		outFile           string
		prefer            string
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "export <connector_id>",
		Short: "Write the setup file of an imported connector",
		Long: "export calls GET /api/v1/connectors/<connector_id>/setup-file.\n\n" +
			"The setup file holds what people added to an imported connector\n" +
			"after the import: the groups and their texts, and per imported\n" +
			"operation its group, its texts for agents, its category and labels,\n" +
			"a stricter risk level or approval, its on/off state and its nine\n" +
			"attributes. It holds the SHA-256 checksum of the API file, not the\n" +
			"API file itself. On the other MEHO, upload the vendor's API file\n" +
			"next to the setup file.\n\n" +
			"The file holds no tenant id, no login id of a person, no target,\n" +
			"no credential, no secret path and no address of the API file.\n" +
			"The same connector state gives the same file, byte for byte.\n\n" +
			"Without -o the file goes to stdout.\n\n" +
			"Role: operator.",
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runExport(cmd, exportOptions{
				ConnectorID:       args[0],
				OutFile:           outFile,
				Prefer:            prefer,
				BackplaneOverride: backplaneOverride,
			})
		},
	}
	cmd.Flags().StringVarP(&outFile, "output", "o", "",
		"write the setup file to this file instead of stdout")
	cmd.Flags().StringVar(&prefer, "prefer", "", preferFlagUsage)
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL to query (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

type exportOptions struct {
	ConnectorID       string
	OutFile           string
	Prefer            string
	BackplaneOverride string
}

func runExport(cmd *cobra.Command, opts exportOptions) error {
	if err := checkPreferFlag(cmd, opts.Prefer, false); err != nil {
		return err
	}
	backplaneURL, err := resolveBackplane(opts.BackplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), classifyBackplaneError(err), false)
	}
	content, err := getSetupFile(cmd.Context(), backplaneURL, opts.ConnectorID, opts.Prefer)
	if err != nil {
		var he *httpResponseError
		if errors.As(err, &he) {
			return renderHTTPStatus(cmd, backplaneURL, he.statusCode, he.body, false)
		}
		return renderRequestError(cmd, backplaneURL, err, false)
	}
	if opts.OutFile == "" {
		_, err = cmd.OutOrStdout().Write(content)
		return err
	}
	if err := os.WriteFile(opts.OutFile, content, 0o600); err != nil {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected(fmt.Sprintf("could not write %s: %v", opts.OutFile, err)), false)
	}
	fmt.Fprintf(cmd.ErrOrStderr(), "wrote the setup file of %s to %s\n", opts.ConnectorID, opts.OutFile)
	return nil
}

// getSetupFile returns the raw bytes of the setup file, so the file on disk
// is the one the backplane wrote (its checksum stays the same).
func getSetupFile(ctx context.Context, backplaneURL, connectorID, prefer string) ([]byte, error) {
	authed, err := newAuthedClient(ctx, backplaneURL)
	if err != nil {
		return nil, err
	}
	params := &api.GetSetupFileEndpointApiV1ConnectorsConnectorIdSetupFileGetParams{}
	if prefer != "" {
		p := api.GetSetupFileEndpointApiV1ConnectorsConnectorIdSetupFileGetParamsPrefer(prefer)
		params.Prefer = &p
	}
	resp, err := retryOn401(ctx, authed,
		func(ctx context.Context) (*api.GetSetupFileEndpointApiV1ConnectorsConnectorIdSetupFileGetResponse, error) {
			return authed.GetSetupFileEndpointApiV1ConnectorsConnectorIdSetupFileGetWithResponse(
				ctx, connectorID, params,
			)
		},
		func(r *api.GetSetupFileEndpointApiV1ConnectorsConnectorIdSetupFileGetResponse) int {
			return r.StatusCode()
		},
	)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode() != http.StatusOK {
		return nil, &httpResponseError{statusCode: resp.StatusCode(), body: resp.Body}
	}
	return resp.Body, nil
}
