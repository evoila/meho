// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package conventions

import (
	"context"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/spf13/cobra"
)

// fakeEditor sets $EDITOR to a shell script that writes the mode of the
// file and of its folder, and the path, to the returned file, and then
// runs body with the file as $1.
func fakeEditor(t *testing.T, body string) string {
	t.Helper()
	if runtime.GOOS == "windows" {
		t.Skip("the fake editor is a shell script; the rights on Windows are tested in internal/privatefile")
	}
	t.Setenv("TMPDIR", t.TempDir())
	dir := t.TempDir()
	report := filepath.Join(dir, "report")
	script := filepath.Join(dir, "editor.sh")
	text := "#!/bin/sh\n" +
		"{ ls -ld \"$1\" | cut -c1-10; ls -ld \"$(dirname \"$1\")\" | cut -c1-10; echo \"$1\"; } > '" + report + "'\n" + body + "\n"
	if err := os.WriteFile(script, []byte(text), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("EDITOR", script)
	return report
}

func editorCmd() *cobra.Command {
	cmd := &cobra.Command{}
	cmd.SetContext(context.Background())
	return cmd
}

// nothingLeft fails when the temp folder of the test still holds a file.
func nothingLeft(t *testing.T) {
	t.Helper()
	left, err := os.ReadDir(os.Getenv("TMPDIR"))
	if err != nil || len(left) != 0 {
		t.Errorf("the editor left files behind: %v (%v)", left, err)
	}
}

func TestRunEditorFileIsOwnerOnlyAndRemoved(t *testing.T) {
	report := fakeEditor(t, `echo swap > "$1.swp"; echo " and more" >> "$1"`)
	got, err := runEditor(editorCmd(), "the rule")
	if err != nil || got != "the rule and more\n" {
		t.Fatalf("got %q, %v", got, err)
	}
	seen, err := os.ReadFile(report)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(seen)), "\n")
	if len(lines) != 3 || lines[0] != "-rw-------" || lines[1] != "drwx------" || !strings.HasSuffix(lines[2], ".md") {
		t.Errorf("want an owner-only .md file in an owner-only folder, got %q", lines)
	}
	nothingLeft(t)
}

func TestRunEditorFailureRemovesTheFile(t *testing.T) {
	for name, body := range map[string]string{
		"the editor fails":            "exit 3",
		"the editor removes the file": `rm "$1"`,
	} {
		t.Run(name, func(t *testing.T) {
			fakeEditor(t, body)
			if got, err := runEditor(editorCmd(), "the rule"); err == nil || got != "" {
				t.Errorf("got %q, %v; want an error and no text", got, err)
			}
			nothingLeft(t)
		})
	}
}

func TestRunEditorWithoutATempFolderFails(t *testing.T) {
	fakeEditor(t, "")
	t.Setenv("TMPDIR", filepath.Join(t.TempDir(), "missing"))
	if _, err := runEditor(editorCmd(), "the rule"); err == nil {
		t.Error("want an error when the temp file cannot be made")
	}
}
