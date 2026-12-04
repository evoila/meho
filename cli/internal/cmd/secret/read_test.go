// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package secret

import (
	"bytes"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/evoila/meho/cli/internal/dispatch"
)

// withStdoutTTY overrides the stdoutIsTTY seam for the duration of the
// test and restores it afterwards. The default (false, "piped") is what
// every test but the TTY-refuse test wants, so tests that need the
// happy path don't have to touch the seam — but the production default
// interrogates the real os.Stdout fd, which under `go test` is a pipe,
// so it already reports false. We pin it explicitly for determinism.
func withStdoutTTY(t *testing.T, isTTY bool) {
	t.Helper()
	prev := stdoutIsTTY
	stdoutIsTTY = func() bool { return isTTY }
	t.Cleanup(func() { stdoutIsTTY = prev })
}

// ---------- command-tree shape ----------

// TestNewRootCmdHasRead — the root command must expose the `read` verb
// alongside `move` (acceptance criterion: wired into NewRootCmd()).
func TestNewRootCmdHasRead(t *testing.T) {
	root := NewRootCmd()
	got := map[string]bool{}
	for _, sub := range root.Commands() {
		got[sub.Name()] = true
	}
	if !got["read"] {
		t.Errorf("secret root is missing the read sub-verb; has %v", got)
	}
}

// TestReadHelpListsFlags — `meho secret read --help` must surface
// --field and --target (acceptance criterion: --help exits 0 and shows
// the flags). The TTY seam is irrelevant here — cobra prints help
// before RunE runs.
func TestReadHelpListsFlags(t *testing.T) {
	cmd := newReadCmd()
	var buf bytes.Buffer
	cmd.SetOut(&buf)
	cmd.SetErr(&buf)
	cmd.SetArgs([]string{"--help"})
	if err := cmd.Execute(); err != nil {
		t.Fatalf("--help execute: %v", err)
	}
	out := buf.String()
	for _, want := range []string{"--field", "--target"} {
		if !strings.Contains(out, want) {
			t.Errorf("read --help output missing %q\n%s", want, out)
		}
	}
}

// TestReadFieldRequired — --field is a required flag; the command exposes
// no inline-value flag that would land a secret in argv.
func TestReadFieldRequired(t *testing.T) {
	cmd := newReadCmd()
	flag := cmd.Flags().Lookup("field")
	if flag == nil {
		t.Fatalf("read is missing the --field flag")
	}
	if ann := flag.Annotations[cobraRequiredAnnotation]; len(ann) == 0 || ann[0] != "true" {
		t.Errorf("--field should be marked required; annotations=%v", flag.Annotations)
	}
	for _, banned := range []string{"value", "secret", "password"} {
		if cmd.Flags().Lookup(banned) != nil {
			t.Errorf("read must NOT expose an inline --%s flag", banned)
		}
	}
}

// ---------- no call, no value ----------

// madeUpPassword is a made-up value a backplane would send in its answer.
const madeUpPassword = "made-up-pw-7703"

// valueBackplane is a backplane that would answer every call with
// madeUpPassword, as a JSON body or as plain text. It counts the calls.
func valueBackplane(t *testing.T, contentType string) (*httptest.Server, *int) {
	t.Helper()
	calls := 0
	srv := mockBackplane(t, map[string]mockHandler{
		"": func(w http.ResponseWriter, r *http.Request) {
			calls++
			w.Header().Set("Content-Type", contentType)
			w.WriteHeader(200)
			_, _ = w.Write([]byte(`{"approval_request_id":"` + approvalStubID +
				`","status":"ok","op_id":"vault.kv.read","result":{"data":{"password":"` +
				madeUpPassword + `"},"version":1}}`))
		},
	})
	t.Cleanup(srv.Close)
	primeToken(t, srv.URL)
	return srv, &calls
}

// TestSecretReadSendsNoCallAndWritesNoValue — a read sends no call to a
// backplane that would answer with a value. stdout stays empty, and
// stderr holds the sentence and the link to the read on the Operations
// page, with no part of the value.
func TestSecretReadSendsNoCallAndWritesNoValue(t *testing.T) {
	srv, calls := valueBackplane(t, "application/json")
	withStdoutTTY(t, false)

	out, errOut, err := runReadCmd(t,
		"--target", "vault-lab", "--field", "password", "--backplane", srv.URL, "secret", "app/db")

	if !errors.Is(err, dispatch.ErrOpError) {
		t.Fatalf("a read must exit 1 via dispatch.ErrOpError; got %v (stderr=%s)", err, errOut)
	}
	if *calls != 0 {
		t.Errorf("a read must send no call; got %d", *calls)
	}
	if out != "" {
		t.Errorf("stdout must be empty; got %q", out)
	}
	link := srv.URL + "/ui/operations?connector_id=vault-1.x&op=vault.kv.read&target=vault-lab"
	if !strings.Contains(errOut, consoleOnlyText+" "+link) {
		t.Errorf("stderr must hold the sentence and the link; got %q", errOut)
	}
	if strings.Contains(errOut, madeUpPassword) {
		t.Errorf("stderr must hold no part of the value; got %q", errOut)
	}
}

// TestSecretReadApprovedSendsNoCall — the two answers a backplane could
// give to the one-time fetch of an approved read: a JSON body and the same
// body as plain text. The command sends no call, so the approval is not
// used and the value page can still give the value once. stdout stays
// empty and stderr holds the sentence and the link, with no part of the
// value.
func TestSecretReadApprovedSendsNoCall(t *testing.T) {
	for _, contentType := range []string{"application/json", "text/plain"} {
		t.Run(contentType, func(t *testing.T) {
			srv, calls := valueBackplane(t, contentType)
			withStdoutTTY(t, false)

			out, errOut, err := runReadCmd(t,
				"--approval", approvalStubID, "--field", "password", "--backplane", srv.URL)

			if exitCodeOf(err) != 4 {
				t.Fatalf("an approved read must exit 4; got %v (stderr %q)", err, errOut)
			}
			if *calls != 0 {
				t.Errorf("the approval must not be used: no call; got %d", *calls)
			}
			if out != "" {
				t.Errorf("stdout must be empty; got %q", out)
			}
			link := srv.URL + "/ui/secret-values/" + approvalStubID
			if !strings.Contains(errOut, consoleOnlyText+" "+link) {
				t.Errorf("stderr must hold the sentence and the link; got %q", errOut)
			}
			if strings.Contains(errOut, madeUpPassword) {
				t.Errorf("stderr must hold no part of the value; got %q", errOut)
			}
		})
	}
}

// TestSecretReadLinkHoldsOnlySchemeHostAndPort — a saved backplane
// address with a password, with a query and with a path: the link starts
// with the scheme, the host and the port only, the command adds the
// console path, and no part of the made-up credential is printed. stderr
// is exactly the sentence and the link, for both forms.
func TestSecretReadLinkHoldsOnlySchemeHostAndPort(t *testing.T) {
	const sentence = "meho: " + consoleOnlyText + " "
	cases := []struct{ name, saved, origin string }{
		{"password", "https://admin:made-up-pw-r4@bp.example:8443", "https://bp.example:8443"},
		{"query", "https://bp.example/?token=made-up-tok-r4", "https://bp.example"},
		{"path", "http://bp.example/made-up-path-r4/api", "http://bp.example"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			primeToken(t, tc.saved)
			withStdoutTTY(t, false)

			out, errOut, err := runReadCmd(t, "--field", "password", "secret", "app/db")
			if !errors.Is(err, dispatch.ErrOpError) || out != "" {
				t.Fatalf("a read must exit 1 with empty stdout; err=%v out=%q", err, out)
			}
			want := sentence + tc.origin + "/ui/operations?connector_id=vault-1.x&op=vault.kv.read\n"
			if errOut != want {
				t.Errorf("stderr:\n got %q\nwant %q", errOut, want)
			}

			out, errOut, err = runReadCmd(t, "--approval", approvalStubID, "--field", "password")
			if exitCodeOf(err) != 4 || out != "" {
				t.Fatalf("an approved read must exit 4 with empty stdout; err=%v out=%q", err, out)
			}
			want = sentence + tc.origin + "/ui/secret-values/" + approvalStubID + "\n"
			if errOut != want {
				t.Errorf("stderr:\n got %q\nwant %q", errOut, want)
			}
		})
	}
}

// TestSecretReadWithAnAddressThatGivesNoLink — an address that is not
// http or https, or has no host: one fixed sentence, no link, and no part
// of the address.
func TestSecretReadWithAnAddressThatGivesNoLink(t *testing.T) {
	for _, saved := range []string{"ftp://bp.example/made-up-r4", "https:///made-up-r4", "made-up-r4"} {
		t.Run(saved, func(t *testing.T) {
			primeToken(t, saved)
			withStdoutTTY(t, false)
			out, errOut, err := runReadCmd(t, "--field", "password", "secret", "app/db")
			if exitCodeOf(err) != 4 || out != "" {
				t.Fatalf("no link must exit 4 with empty stdout; err=%v out=%q", err, out)
			}
			if !strings.Contains(errOut, noLinkText) || strings.Contains(errOut, "made-up-r4") {
				t.Errorf("stderr must be the fixed sentence only; got %q", errOut)
			}
		})
	}
}

// TestSecretReadSourceHoldsNoValueCall — the package source holds no call
// to the approved-fetch route and no reveal_secret parameter, and read.go
// sends no operation call at all.
func TestSecretReadSourceHoldsNoValueCall(t *testing.T) {
	files, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatalf("glob: %v", err)
	}
	for _, name := range files {
		if strings.HasSuffix(name, "_test.go") {
			continue
		}
		raw, err := os.ReadFile(name)
		if err != nil {
			t.Fatalf("read %s: %v", name, err)
		}
		banned := []string{"RevealApprovedRequest", "/reveal", "reveal_secret"}
		if name == "read.go" {
			banned = append(banned, ".Call(", "NewAuthedClient")
		}
		for _, word := range banned {
			if strings.Contains(string(raw), word) {
				t.Errorf("%s holds %q: meho secret read sends no call that can return a value", name, word)
			}
		}
	}
}

// ---------- TTY-refuse guardrail ----------

// TestSecretReadRefusesTTY — with stdout a real terminal, the verb writes
// NOTHING to stdout, writes a refusal to stderr, exits non-zero, and sends
// no call.
func TestSecretReadRefusesTTY(t *testing.T) {
	srv, calls := valueBackplane(t, "application/json")
	withStdoutTTY(t, true) // stdout is a terminal → must refuse

	cmd := newReadCmd()
	var out, errBuf bytes.Buffer
	cmd.SetOut(&out)
	cmd.SetErr(&errBuf)
	cmd.SetArgs([]string{
		"--target", "v", "--field", "password", "--backplane", srv.URL, "secret", "p",
	})
	err := cmd.Execute()
	if err == nil {
		t.Fatalf("expected a non-nil (non-zero exit) error on a TTY refusal")
	}
	if out.Len() != 0 {
		t.Errorf("stdout must be empty on TTY refusal; got %q", out.String())
	}
	if !strings.Contains(errBuf.String(), "pipe-only") {
		t.Errorf("stderr should carry the pipe-only refusal; got %q", errBuf.String())
	}
	if *calls != 0 {
		t.Errorf("the verb must send no call; got %d", *calls)
	}
}

// the wrong (or a non-existent) connector.
func TestVaultConnectorFrozen(t *testing.T) {
	if vaultConnectorID != "vault-1.x" {
		t.Fatalf("vaultConnectorID drifted: got %q want vault-1.x", vaultConnectorID)
	}
	if opKVRead != "vault.kv.read" {
		t.Fatalf("opKVRead drifted: got %q want vault.kv.read", opKVRead)
	}
}

// ---------- approved reads (--approval) ----------

const approvalStubID = "3f2b9c1e-1111-4000-8000-000000000042"

// exitCodeOf returns the exit code a rendered error carries, or -1.
func exitCodeOf(err error) int {
	var coded interface{ ExitCode() int }
	if errors.As(err, &coded) {
		return coded.ExitCode()
	}
	return -1
}

// runReadCmd runs `meho secret read` with args and returns stdout,
// stderr and the error.
func runReadCmd(t *testing.T, args ...string) (string, string, error) {
	t.Helper()
	cmd := newReadCmd()
	var out, errBuf bytes.Buffer
	cmd.SetOut(&out)
	cmd.SetErr(&errBuf)
	cmd.SetArgs(args)
	err := cmd.Execute()
	return out.String(), errBuf.String(), err
}

// TestSecretReadApprovalTakesNoArgs — with --approval the mount and path
// come from the request, so extra arguments are refused.
func TestSecretReadApprovalTakesNoArgs(t *testing.T) {
	withStdoutTTY(t, false)
	_, _, err := runReadCmd(t, "--approval", approvalStubID, "--field", "password", "secret", "app/db")
	if err == nil {
		t.Fatalf("--approval with mount and path must be refused")
	}
}

// TestSecretReadApprovedRefusesTTY — the pipe-only guard holds for an
// approved read too.
func TestSecretReadApprovedRefusesTTY(t *testing.T) {
	withStdoutTTY(t, true)
	out, _, err := runReadCmd(t, "--approval", approvalStubID, "--field", "password")
	if err == nil || out != "" {
		t.Fatalf("a terminal must get a refusal and no value; out=%q err=%v", out, err)
	}
}
