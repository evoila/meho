// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package cmd

import (
	"strings"
	"testing"
)

// TestSecretReadIsAnUnknownCommand: `meho secret` has no `read`. Every
// form of the call gets cobra's "unknown command" error as one
// usage_error, exits non-zero and writes nothing to stdout. So a script
// that reads stdout as a value gets an empty value and a failed exit,
// and a script that asks for the help of the command to see if it is
// there gets a failed exit too.
func TestSecretReadIsAnUnknownCommand(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())

	want := "meho: usage_error: unknown command \"read\" for \"meho secret\" (run 'meho secret --help' for usage)\n"
	forms := [][]string{
		{"secret", "read"},
		{"secret", "read", "kv", "app/db"},
		{"secret", "read", "kv", "app/db", "--field", "password"},
		{"secret", "read", "--target", "vault-main", "kv", "app/db", "--field", "password"},
		{"secret", "read", "--approval", "3f2b9c1e-0000-4000-8000-000000000000", "--field", "password"},
		{"secret", "read", "--field", "password"},
		{"secret", "read", "--help"},
		{"secret", "read", "-h"},
		{"secret", "read", "--field", "password", "--help"},
		{"secret", "read", "kv", "app/db", "--help"},
		{"secret", "--help", "read"},
		{"secret", "-h", "read"},
		{"secret", "--help", "--", "read"},
		{"secret", "--", "read"},
		{"help", "secret", "read"},
		{"help", "secret", "read", "kv", "app/db"},
	}
	for _, argv := range forms {
		name := "meho " + strings.Join(argv, " ")
		stdout, stderr, exit := runCLI(t, argv...)
		if exit != 1 || stdout != "" || stderr != want {
			t.Errorf("%s: exit=%d stdout=%q stderr=%q, want exit 1, no stdout, stderr %q",
				name, exit, stdout, stderr, want)
		}
	}
}

// TestHelpBeforeSecretReadFails: with --help before the group, the root
// command gives its own "unknown command" error. It exits non-zero and
// prints no help.
func TestHelpBeforeSecretReadFails(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())

	stdout, stderr, exit := runCLI(t, "--help", "secret", "read")
	if exit != 1 || stdout != "" || !strings.Contains(stderr, "unknown command \"read\"") {
		t.Errorf("meho --help secret read: exit=%d stdout=%q stderr=%q, want exit 1, no stdout, an unknown command error",
			exit, stdout, stderr)
	}
}

// TestSecretUnknownWordNeverPrintsHelp: the same holds for every word
// under `meho secret` that is no sub-command, also next to a flag that
// the group does not have. No such call exits 0.
func TestSecretUnknownWordNeverPrintsHelp(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())

	for _, tc := range []struct {
		argv []string
		want string
	}{
		{[]string{"secret", "nosuch", "--help"}, "unknown command \"nosuch\" for \"meho secret\""},
		{[]string{"help", "secret", "nosuch"}, "unknown command \"nosuch\" for \"meho secret\""},
		{[]string{"secret", "move", "--help", "read"}, ""},
		{[]string{"secret", "--no-such-flag", "value", "read", "--help"}, "unknown command \"read\" for \"meho secret\""},
		{[]string{"secret", "--no-such-flag", "read", "--help"}, "unknown flag: --no-such-flag"},
		{[]string{"secret", "--no-such-flag"}, "unknown flag: --no-such-flag"},
	} {
		name := "meho " + strings.Join(tc.argv, " ")
		stdout, stderr, exit := runCLI(t, tc.argv...)
		if tc.want == "" {
			// A word after a real sub-command is that command's own
			// business: its help still works.
			if exit != 0 || !strings.Contains(stdout, "--from") {
				t.Errorf("%s: exit=%d stdout=%q, want the help of move", name, exit, stdout)
			}
			continue
		}
		wantErr := "meho: usage_error: " + tc.want + " (run 'meho secret --help' for usage)\n"
		if exit != 1 || stdout != "" || stderr != wantErr {
			t.Errorf("%s: exit=%d stdout=%q stderr=%q, want exit 1, no stdout, stderr %q",
				name, exit, stdout, stderr, wantErr)
		}
	}
}

// TestSecretGroupKeepsMove: the group still prints its help, and
// `meho secret move --help` still works.
func TestSecretGroupKeepsMove(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())

	for _, argv := range [][]string{{"secret"}, {"secret", "--help"}, {"secret", "-h"}, {"help", "secret"}} {
		stdout, stderr, exit := runCLI(t, argv...)
		if exit != 0 || stderr != "" || !strings.Contains(stdout, "\n  move ") || strings.Contains(stdout, "\n  read ") {
			t.Errorf("meho %s: exit=%d stderr=%q stdout=%q, want the help with move and without read",
				strings.Join(argv, " "), exit, stderr, stdout)
		}
	}

	for _, argv := range [][]string{{"secret", "move", "--help"}, {"help", "secret", "move"}} {
		name := "meho " + strings.Join(argv, " ")
		stdout, stderr, exit := runCLI(t, argv...)
		if exit != 0 || stderr != "" {
			t.Fatalf("%s: exit=%d stderr=%q", name, exit, stderr)
		}
		for _, flag := range []string{"--from", "--to", "--reason", "--merge"} {
			if !strings.Contains(stdout, flag) {
				t.Errorf("%s: stdout misses %q:\n%s", name, flag, stdout)
			}
		}
	}
}
