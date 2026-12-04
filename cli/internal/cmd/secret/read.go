// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package secret

import (
	"fmt"
	"net/url"
	"os"
	"strings"

	"github.com/google/uuid"
	"github.com/spf13/cobra"
	"golang.org/x/term"

	"github.com/evoila/meho/cli/internal/auth"
	"github.com/evoila/meho/cli/internal/dispatch"
	"github.com/evoila/meho/cli/internal/output"
)

// opKVRead and vaultConnectorID name the Vault KV read in the console link
// that `meho secret read` prints.
const (
	opKVRead         = "vault.kv.read"
	vaultConnectorID = "vault-1.x"
)

// stdoutIsTTY is the injectable seam test code uses to fake the presence
// (or absence) of a real terminal on stdout. The default implementation
// interrogates os.Stdout's file descriptor via golang.org/x/term, the
// canonical Go answer for "is this an interactive shell?"
// (devops_best_practices.md §CLI conventions: raw machine-readable output
// only when piped, never onto a live terminal). It mirrors the stdinIsTTY
// seam in cli/internal/cmd/runbook/runbook.go, but guards stdout because
// this verb's contract is "pipe-only": a raw secret must never hit a
// terminal.
var stdoutIsTTY = defaultStdoutIsTTY

// defaultStdoutIsTTY returns true when stdout is a real terminal. The
// indirection through a named function (not a literal in the stdoutIsTTY
// var initializer) lets tests reset the var to production behaviour after
// overriding it.
func defaultStdoutIsTTY() bool {
	return term.IsTerminal(int(os.Stdout.Fd()))
}

// newReadCmd returns the `meho secret read` command. MEHO shows secret
// values only in the web console, so the command sends no call: it prints
// one sentence and the link to the console on stderr and writes no value.
func newReadCmd() *cobra.Command {
	var (
		targetName        string
		field             string
		backplaneOverride string
		approvalID        string
	)
	cmd := &cobra.Command{
		Use:   "read <mount> <path> | read --approval <id>",
		Short: "Print the web console link for a secret field (writes no value)",
		Long: "MEHO shows secret values only in the web console. read sends no\n" +
			"call: it writes no value, prints one sentence and the link to the\n" +
			"read of op_id=\"vault.kv.read\" (connector_id=\"vault-1.x\") on the\n" +
			"console's Operations page on stderr, and exits 1. The person opens\n" +
			"the link and sees the value there.\n\n" +
			"The command refuses to start when stdout is a real terminal, and\n" +
			"every message goes to stderr; stdout stays empty.\n\n" +
			"With `--approval <id>` the command sends no call either: it prints\n" +
			"one sentence and the link to the value page of the request in the\n" +
			"web console on stderr, and exits 4. The approval is not used: the\n" +
			"person who sent the request sees the value once on that page.\n\n" +
			"Exit codes: 1 for a read, 4 for an approved read or an id that is\n" +
			"not a request id.",
		Example: "  meho secret read --target vault-lab secret app/db --field password > /dev/null",
		Args: func(cmd *cobra.Command, args []string) error {
			if approvalID != "" {
				return cobra.NoArgs(cmd, args)
			}
			return cobra.ExactArgs(2)(cmd, args)
		},
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, _ []string) error {
			if approvalID != "" {
				return runReadApproved(cmd, approvalID, backplaneOverride)
			}
			return runRead(cmd, targetName, backplaneOverride)
		},
	}
	cmd.Flags().StringVar(&targetName, "target", "",
		"Vault target slug, named in the console link")
	cmd.Flags().StringVar(&field, "field", "",
		"key within the secret's data map (required); no value is written")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL (defaults to the URL from the most recent `meho login`)")
	cmd.Flags().StringVar(&approvalID, "approval", "",
		"id of an approved read request: prints the link to its value page in the web console; writes no value")
	if err := cmd.MarkFlagRequired("field"); err != nil {
		panic(err) // programmer error: the flag is defined directly above
	}
	return cmd
}

// runRead resolves the backplane, refuses on a TTY, and prints the
// sentence and the link to the read on the console's Operations page. It
// sends no call: MEHO shows secret values only in the web console, so the
// command builds the link itself, in the form the backplane gives, and
// writes no value. stdout stays empty.
func runRead(cmd *cobra.Command, targetName, backplaneOverride string) error {
	if stdoutIsTTY() {
		return output.RenderError(cmd.ErrOrStderr(), output.Unexpected(
			"refusing to write a raw secret to a terminal; `meho secret read` is "+
				"pipe-only — redirect or pipe stdout (e.g. `$(meho secret read …)`)",
		), false)
	}
	origin, serr := consoleOrigin(backplaneOverride)
	if serr != nil {
		return output.RenderError(cmd.ErrOrStderr(), serr, false)
	}
	query := url.Values{"connector_id": {vaultConnectorID}, "op": {opKVRead}}
	if targetName != "" {
		query.Set("target", targetName)
	}
	printConsoleLink(cmd, origin+"/ui/operations?"+query.Encode())
	return dispatch.ErrOpError
}

// consoleOnlyText is the sentence the backplane sends with the console link.
const consoleOnlyText = "MEHO shows secret values only in the web console. " +
	"A person opens this link, runs the read there and sees the value:"

// printConsoleLink writes the sentence and link on stderr.
func printConsoleLink(cmd *cobra.Command, link string) {
	fmt.Fprintf(cmd.ErrOrStderr(), "meho: %s %s\n", consoleOnlyText, link)
}

// noLinkText is the answer when the backplane address gives no link.
const noLinkText = "the backplane address is not an http or https address with a host, so there is no link"

// consoleOrigin is the scheme, host and port of the backplane address (the
// --backplane flag, else the last `meho login`); nothing else of it is printed.
func consoleOrigin(override string) (string, *output.StructuredError) {
	raw := override
	if raw == "" {
		cfg, err := auth.LoadConfig()
		if err != nil {
			return "", classifyBackplaneError(&errNoBackplaneConfigured{inner: err})
		}
		raw = cfg.BackplaneURL
	}
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return "", output.Unexpected(noLinkText)
	}
	return u.Scheme + "://" + u.Host, nil
}

// exitCode ends the command with the code and prints nothing more.
type exitCode int

func (exitCode) Error() string   { return "" }
func (c exitCode) ExitCode() int { return int(c) }

// runReadApproved prints the sentence and the link to the value page of the
// approved request. It sends no call, so the approval is not used: the
// person who sent the request sees the value once on that page. The
// pipe-only guard and the stdout/stderr split are the same as runRead.
func runReadApproved(cmd *cobra.Command, idArg, backplaneOverride string) error {
	if stdoutIsTTY() {
		return output.RenderError(cmd.ErrOrStderr(), output.Unexpected(
			"refusing to write a raw secret to a terminal; `meho secret read` is "+
				"pipe-only — redirect or pipe stdout (e.g. `$(meho secret read …)`)",
		), false)
	}
	requestID, err := uuid.Parse(idArg)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(),
			output.Unexpected(fmt.Sprintf("--approval %q is not a request id: %v", idArg, err)), false)
	}
	origin, serr := consoleOrigin(backplaneOverride)
	if serr != nil {
		return output.RenderError(cmd.ErrOrStderr(), serr, false)
	}
	printConsoleLink(cmd, origin+"/ui/secret-values/"+requestID.String())
	return exitCode(output.ExitUnexpected)
}
