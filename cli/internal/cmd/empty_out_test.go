// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package cmd

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// Every command that prints its file without the file flag refuses the
// flag with an empty value: it calls nothing and prints nothing.
func TestExportsRefuseAnEmptyFileFlag(t *testing.T) {
	for _, args := range [][]string{
		{"settings", "export", "--out", ""},
		{"targets", "export", "--out", ""},
		{"policy", "export", "--output", ""},
		{"policy", "export", "-o", ""},
		{"dashboard", "export", "disks", "--output", ""},
		{"connector", "export", "gh-rest-3", "--output", ""},
	} {
		t.Run(strings.Join(args[:len(args)-1], " "), func(t *testing.T) {
			t.Setenv("XDG_CONFIG_HOME", t.TempDir())
			called := false
			srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { called = true }))
			defer srv.Close()
			root := newRootCmd()
			var stdout, stderr bytes.Buffer
			root.SetOut(&stdout)
			root.SetErr(&stderr)
			root.SetArgs(append(args, "--backplane", srv.URL))
			if err := root.Execute(); err == nil {
				t.Error("want an error")
			}
			if called || stdout.Len() != 0 {
				t.Errorf("called MEHO: %v, stdout: %q", called, stdout.String())
			}
			if !strings.Contains(stderr.String(), " is empty: name a file, or leave out --out") {
				t.Errorf("stderr: %q", stderr.String())
			}
		})
	}
}
