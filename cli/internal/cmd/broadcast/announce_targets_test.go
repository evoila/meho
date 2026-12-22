// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package broadcast

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
)

// MEHO takes "target": null as no target, but it refuses "targets": null.
// So "targets" goes out only as a list with names in it.
func TestAnnounceNeverSendsNullTargets(t *testing.T) {
	cases := map[string]struct {
		args          []string
		target, names string
	}{
		"--target alone":     {[]string{"--target", "cluster-a"}, `"cluster-a"`, ""},
		"--targets alone":    {[]string{"--targets", "cluster-a,cluster-b"}, "null", `["cluster-a","cluster-b"]`},
		"both":               {[]string{"--target", "cluster-a", "--targets", "cluster-b"}, `"cluster-a"`, `["cluster-b"]`},
		"neither":            {nil, "null", ""},
		"--targets is empty": {[]string{"--targets", ""}, "null", ""},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			var sent map[string]json.RawMessage
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if err := json.NewDecoder(r.Body).Decode(&sent); err != nil {
					t.Errorf("decode: %v", err)
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusCreated)
				_, _ = io.WriteString(w, `{"event_id":"11111111-1111-1111-1111-111111111111","claim_id":"22222222-2222-2222-2222-222222222222","phase":"start","owner_sub":"agent:triage","admission":"agent_principal","replayed":false,"delivery_pending":false,"ttl_minutes":30}`)
			}))
			defer srv.Close()
			seedXDGAndToken(t, srv.URL)
			cmd := newAnnounceCmd()
			cmd.SetOut(io.Discard)
			cmd.SetErr(io.Discard)
			cmd.SetArgs(append([]string{"start work", "--backplane", srv.URL}, tc.args...))
			if err := cmd.Execute(); err != nil {
				t.Fatalf("announce: %v", err)
			}
			for field, want := range map[string]string{"target": tc.target, "targets": tc.names} {
				got, there := sent[field]
				if string(got) != want || there != (want != "") {
					t.Errorf("%s: sent %q (there: %v), want %q", field, got, there, want)
				}
			}
		})
	}
}
