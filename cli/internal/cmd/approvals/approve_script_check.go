// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"bufio"
	"fmt"
	"io"
	"net/url"
	"os"
	"strings"

	"github.com/spf13/cobra"
	"golang.org/x/term"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/output"
)

// scriptQuestion is the question before a one-id approve of a script.
const scriptQuestion = "Type yes, or the script's SHA-256, to approve. Anything else stops: "

// scriptOpID and rootScriptOpID are the operations that run a script: as
// the SSH login, and as root. Their requests are asked about also when MEHO
// could not build their preview.
const (
	scriptOpID     = "linux.script.run"
	rootScriptOpID = "linux.script.run_as_root"
)

// onItsOwn is the sentence several ids and --in-order print instead of
// asking about a script request. They never send a decision for one.
func onItsOwn(id string) string {
	return fmt.Sprintf("request %s runs a script. Approve this request on its own, with `meho approvals approve %s`", id, id)
}

// noPreviewReason says why a script request without a preview shows no
// SHA-256.
const noPreviewReason = "MEHO could not build the preview of this script, so it shows no script and no SHA-256."

// inputIsTerminal reports whether a person is at the keyboard. Tests
// override it.
var inputIsTerminal = func(in io.Reader) bool {
	f, ok := in.(*os.File)
	return ok && term.IsTerminal(int(f.Fd()))
}

// scriptSHA256 returns the SHA-256 that MEHO shows for the script of a
// request, or "" when it shows none.
func scriptSHA256(preview map[string]interface{}) string {
	sha, _ := preview["script_sha256"].(string)
	return strings.TrimSpace(sha)
}

// shownServer is the address of the MEHO a prompt asks about, without a
// login that the address may hold.
func shownServer(backplaneURL string) string {
	trimmed := strings.TrimSpace(backplaneURL)
	if trimmed == "" {
		return "unknown"
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.String() == "" {
		return "unknown"
	}
	u.User = nil
	if s := output.SafeText(u.String()); s != "" {
		return s
	}
	return "unknown"
}

// serverLine is the line that names the server under the header of a
// prompt (see showRequest).
func serverLine(backplaneURL string) string {
	return "\n  Server:       " + shownServer(backplaneURL)
}

// printScriptBlock prints the short script block of a one-id approve: the
// server, the size, the SHA-256 (or why there is none), the reviewed copy, the check
// result, and where to read the whole script. It does not print the text.
func printScriptBlock(w io.Writer, backplaneURL, idArg string, preview map[string]interface{}) {
	server := shownServer(backplaneURL)
	fmt.Fprintln(w, "\nThis request runs a script.")
	fmt.Fprintf(w, "  Server:           %s\n", server)
	if size, ok := preview["script_bytes"].(float64); ok {
		fmt.Fprintf(w, "  Size:             %d bytes\n", int64(size))
	}
	if sha := scriptSHA256(preview); sha != "" {
		fmt.Fprintf(w, "  SHA-256:          %s\n", output.SafeText(sha))
	} else if hidden, _ := preview["script_values_hidden"].(bool); hidden {
		fmt.Fprintln(w, "  SHA-256:          none. Values that look like secrets were hidden, so MEHO shows no SHA-256.")
	} else if reason, _ := preview["script_unavailable"].(string); reason != "" {
		fmt.Fprintf(w, "  SHA-256:          none. %s\n", output.SafeText(reason))
	} else {
		fmt.Fprintln(w, "  SHA-256:          none. MEHO shows no SHA-256 for this script.")
	}
	if ref, _ := preview["script_ref"].(string); ref != "" {
		fmt.Fprintf(w, "  Reviewed copy:    %s\n", output.SafeText(ref))
	}
	if check, _ := preview["script_check"].(string); check != "" {
		fmt.Fprintf(w, "  SHA-256 check:    %s\n", output.SafeText(check))
	}
	fmt.Fprintf(w, "  Read the whole script: `meho approvals show %s --backplane %s`, or the approvals page of the console.\n", idArg, server)
}

// scriptRequest returns the script preview of a request (nil when MEHO
// sent none) and whether the request runs a script. A request runs a
// script when its operation is linux.script.run or linux.script.run_as_root,
// or its preview carries a script. Every approve path uses this one check.
func scriptRequest(d *api.ApprovalRequestView) (map[string]interface{}, bool) {
	preview := scriptPreview(d.ProposedEffect)
	return preview, preview != nil || d.OpId == scriptOpID || d.OpId == rootScriptOpID
}

// confirmScript shows the script block of a one-id approve and asks. It
// returns "" when the person may approve, or the plain reason why not.
func confirmScript(cmd *cobra.Command, backplaneURL, idArg string, detail *api.ApprovalRequestView) string {
	preview, isScript := scriptRequest(detail)
	if !isScript {
		return ""
	}
	if preview == nil {
		preview = map[string]interface{}{"script_unavailable": noPreviewReason}
	}
	w := cmd.ErrOrStderr()
	printScriptBlock(w, backplaneURL, idArg, preview)
	in := cmd.InOrStdin()
	return askScript(bufio.NewReader(in), inputIsTerminal(in), w, preview, scriptQuestion)
}

// askScript asks about a request that runs a script, on every approve
// path. It returns "" when the person may approve, or the plain reason
// why not. From a terminal, "yes" approves. The script's SHA-256
// approves from a terminal or a pipe, when it matches. Anything else
// stops.
func askScript(in *bufio.Reader, terminal bool, w io.Writer, preview map[string]interface{}, question string) string {
	fmt.Fprint(w, question)
	line, _ := in.ReadString('\n')
	answer := strings.TrimSpace(line)
	fmt.Fprintln(w)
	sha := scriptSHA256(preview)
	if !isSHA256(sha) {
		// Only a real SHA-256 can be typed as the answer.
		sha = ""
	}
	switch {
	case sha != "" && strings.EqualFold(answer, sha):
		return ""
	case sha != "" && len(answer) == len(sha) && isHex(answer):
		return "That SHA-256 does not match the script of this request. Nothing was approved."
	case strings.EqualFold(answer, "yes") && terminal:
		return ""
	case strings.EqualFold(answer, "yes"):
		if sha == "" {
			return "Nothing was approved: this script has no SHA-256, and yes is only taken from a terminal."
		}
		return "Nothing was approved: yes is only taken from a terminal. On a pipe, give the script's SHA-256."
	default:
		return "Nothing was approved: you did not type yes or the script's SHA-256."
	}
}

// isSHA256 reports whether s is a SHA-256 written as 64 hex characters.
func isSHA256(s string) bool {
	return len(s) == 64 && isHex(s)
}

func isHex(s string) bool {
	for _, c := range s {
		if !strings.ContainsRune("0123456789abcdefABCDEF", c) {
			return false
		}
	}
	return true
}
