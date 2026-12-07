// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package cmd

import (
	"strings"
	"testing"
)

// TestSecretReadIsAnUnknownCommand: `meho secret` has no `read`. The
// plain form gets cobra's "unknown command" error as one usage_error.
// Every form exits non-zero and writes nothing to stdout, so a script
// that reads stdout as a value gets an empty value and a failed exit.
func TestSecretReadIsAnUnknownCommand(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())

	stdout, stderr, exit := runCLI(t, "secret", "read")
	want := "meho: usage_error: unknown command \"read\" for \"meho secret\" (run 'meho secret --help' for usage)\n"
	if exit != 1 || stdout != "" || stderr != want {
		t.Errorf("secret read: exit=%d stdout=%q stderr=%q, want exit 1, no stdout, stderr %q",
			exit, stdout, stderr, want)
	}

	forms := [][]string{
		{"secret", "read", "kv", "app/db"},
		{"secret", "read", "kv", "app/db", "--field", "password"},
		{"secret", "read", "--target", "vault-main", "kv", "app/db", "--field", "password"},
		{"secret", "read", "--approval", "3f2b9c1e-0000-4000-8000-000000000000", "--field", "password"},
		{"secret", "read", "--help"},
	}
	for _, argv := range forms {
		name := "meho " + strings.Join(argv, " ")
		stdout, stderr, exit := runCLI(t, argv...)
		if argv[len(argv)-1] == "--help" {
			// --help of the group: the help lists no `read`.
			if exit != 0 || strings.Contains(stdout, "\n  read ") {
				t.Errorf("%s: exit=%d stdout=%q, want the group's help without read", name, exit, stdout)
			}
			continue
		}
		if exit == 0 {
			t.Errorf("%s: exit 0, want non-zero", name)
		}
		if stdout != "" {
			t.Errorf("%s: stdout %q, want empty", name, stdout)
		}
		if !strings.HasPrefix(stderr, "meho: usage_error: ") {
			t.Errorf("%s: stderr %q, want one usage_error", name, stderr)
		}
	}
}

// TestSecretGroupKeepsMove: the group still prints its help, and
// `meho secret move --help` still works.
func TestSecretGroupKeepsMove(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())

	for _, argv := range [][]string{{"secret"}, {"secret", "--help"}} {
		stdout, stderr, exit := runCLI(t, argv...)
		if exit != 0 || stderr != "" || !strings.Contains(stdout, "\n  move ") || strings.Contains(stdout, "\n  read ") {
			t.Errorf("meho %s: exit=%d stderr=%q stdout=%q, want the help with move and without read",
				strings.Join(argv, " "), exit, stderr, stdout)
		}
	}

	stdout, stderr, exit := runCLI(t, "secret", "move", "--help")
	if exit != 0 || stderr != "" {
		t.Fatalf("secret move --help: exit=%d stderr=%q", exit, stderr)
	}
	for _, flag := range []string{"--from", "--to", "--reason", "--merge"} {
		if !strings.Contains(stdout, flag) {
			t.Errorf("secret move --help: stdout misses %q:\n%s", flag, stdout)
		}
	}
}
