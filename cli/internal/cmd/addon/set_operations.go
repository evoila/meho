// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package addon

import (
	"context"
	"fmt"
	"net/http"

	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/backplane"
	"github.com/evoila/meho/cli/internal/dispatch"
	"github.com/evoila/meho/cli/internal/output"
)

// adminApprovesNote is printed after the approval hint: the approval of a
// change of rights is refused on the command line.
const adminApprovesNote = "an Admin approves it in the web console; nothing changes before that"

// newSetOperationsCmd returns the `meho addon set-operations <name>` command.
func newSetOperationsCmd() *cobra.Command {
	var (
		on                bool
		off               bool
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "set-operations <name> (--on | --off)",
		Short: "Ask to turn a paired add-on's access to operations on or off (waits for an Admin)",
		Long: "set-operations calls PUT " +
			"/api/v1/addons/pairings/{name}/operations-access. It changes the " +
			"choice made at pairing without pairing the add-on anew: the add-on " +
			"keeps its login, its client secret, its read limits, its standing " +
			"grants and its open requests.\n\n" +
			"With --on the add-on's login gets the operator role, and the " +
			"operations routes open with the next token the add-on gets. With " +
			"--off its login gets the read_only role, and the operations routes " +
			"are closed at once.\n\n" +
			"You need the tenant_admin role to ask. The request waits until an Admin " +
			"approves it in the web console; nothing changes before that. The " +
			"command prints the id of the approval request and exits 0.",
		Example:       "  meho addon set-operations automation --on",
		Args:          cobra.ExactArgs(1),
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			if on == off {
				return output.RenderError(cmd.ErrOrStderr(),
					output.Usage(fmt.Sprintf("give exactly one of --on and --off (run '%s --help' for usage)",
						cmd.CommandPath())),
					jsonOut)
			}
			return runSetOperations(cmd, setOperationsOptions{
				Name:              args[0],
				Operations:        on,
				JSONOut:           jsonOut,
				BackplaneOverride: backplaneOverride,
			})
		},
	}
	cmd.Flags().BoolVar(&on, "on", false, "let the add-on use operations")
	cmd.Flags().BoolVar(&off, "off", false, "take the add-on's access to operations away")
	cmd.Flags().BoolVar(&jsonOut, "json", false,
		"emit the answer as JSON, with the approval request id, instead of the human summary")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

type setOperationsOptions struct {
	Name              string
	Operations        bool
	JSONOut           bool
	BackplaneOverride string
}

func runSetOperations(cmd *cobra.Command, opts setOperationsOptions) error {
	if msg := checkAddonName(opts.Name); msg != "" {
		return output.RenderError(cmd.ErrOrStderr(), output.Usage(msg), opts.JSONOut)
	}
	backplaneURL, err := backplane.Resolve(opts.BackplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), opts.JSONOut)
	}
	resp, err := putOperationsAccess(cmd.Context(), backplaneURL, opts)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, opts.JSONOut)
	}
	if resp.StatusCode() != http.StatusAccepted {
		return renderHTTPStatus(cmd, backplaneURL, opts.Name, setOperationsRoleAdvice,
			resp.StatusCode(), resp.Body, opts.JSONOut)
	}
	waits, err := dispatch.RenderRESTParked(cmd.OutOrStdout(), resp.Body, opts.JSONOut)
	if err != nil {
		return err
	}
	if !waits {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected("set-operations: the answer has no approval request id"), opts.JSONOut)
	}
	if !opts.JSONOut {
		fmt.Fprintf(cmd.OutOrStdout(), "  %s\n", adminApprovesNote)
	}
	return nil
}

func putOperationsAccess(
	ctx context.Context,
	backplaneURL string,
	opts setOperationsOptions,
) (*api.SetOperationsAccessApiV1AddonsPairingsNameOperationsAccessPutResponse, error) {
	authed, err := newAuthedClient(ctx, backplaneURL)
	if err != nil {
		return nil, err
	}
	return retryOn401(ctx, authed,
		func(ctx context.Context) (*api.SetOperationsAccessApiV1AddonsPairingsNameOperationsAccessPutResponse, error) {
			return authed.SetOperationsAccessApiV1AddonsPairingsNameOperationsAccessPutWithResponse(
				ctx,
				opts.Name,
				&api.SetOperationsAccessApiV1AddonsPairingsNameOperationsAccessPutParams{},
				api.SetOperationsAccessRequest{OperationsAccess: opts.Operations},
			)
		},
		func(r *api.SetOperationsAccessApiV1AddonsPairingsNameOperationsAccessPutResponse) int {
			return r.StatusCode()
		},
	)
}
