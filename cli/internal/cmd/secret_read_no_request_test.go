// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package cmd

import (
	"bytes"
	"net/http"
	"testing"

	"github.com/evoila/meho/cli/internal/auth"
)

// failingTransport fails the test on any request.
type failingTransport struct{ t *testing.T }

func (f failingTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	f.t.Errorf("meho secret read sent a request: %s %s", r.Method, r.URL.Path)
	return nil, http.ErrHandlerTimeout
}

// TestSecretReadThroughTheRootSendsNoRequest runs both forms of `meho
// secret read` through the real root command after a login: the command
// discovery is skipped, no request is sent, and stderr is exactly the
// sentence and the link.
func TestSecretReadThroughTheRootSendsNoRequest(t *testing.T) {
	const backplane = "https://backplane.example"
	const sentence = "meho: MEHO shows secret values only in the web console. " +
		"A person opens this link, runs the read there and sees the value: "
	cases := []struct {
		name   string
		args   []string
		stderr string
	}{
		{
			"direct",
			[]string{"secret", "read", "--target", "vault-lab", "--field", "password", "secret", "app/db"},
			sentence + backplane + "/ui/operations?connector_id=vault-1.x&op=vault.kv.read&target=vault-lab\n",
		},
		{
			"approval",
			[]string{"secret", "read", "--approval", "3f2b9c1e-1111-4000-8000-000000000042", "--field", "password"},
			sentence + backplane + "/ui/secret-values/3f2b9c1e-1111-4000-8000-000000000042\n",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			xdg := withTempXDG(t)
			t.Setenv("CLAUDE_PLUGIN_ROOT", "")
			seedCreds(t, xdg, backplane, auth.StoredToken{BackplaneURL: backplane, AccessToken: jwtMarker})
			t.Cleanup(setDynamicRegistrar(nil))
			prev := http.DefaultTransport
			http.DefaultTransport = failingTransport{t: t}
			t.Cleanup(func() { http.DefaultTransport = prev })

			root := newRootCmdFor(tc.args)
			var stdout, stderr bytes.Buffer
			root.SetOut(&stdout)
			root.SetErr(&stderr)
			root.SetArgs(tc.args)
			if err := root.Execute(); err == nil {
				t.Fatalf("secret read must end with a non-zero exit")
			}
			if stdout.Len() != 0 {
				t.Errorf("stdout must be empty; got %q", stdout.String())
			}
			if stderr.String() != tc.stderr {
				t.Errorf("stderr:\n got %q\nwant %q", stderr.String(), tc.stderr)
			}
		})
	}
}
