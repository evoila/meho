// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package sessions

import (
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"testing"
)

// The names of testdata/secret_names.json, with their answers. The
// server's tests (backend/tests/test_secret_name_shared_table.py) read the
// same table, so the laptop check and the server check give the same
// answer for each name.
func secretNameTable(t *testing.T) map[string]bool {
	t.Helper()
	data, err := os.ReadFile("testdata/secret_names.json")
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Secret []string `json:"secret"`
		Plain  []string `json:"plain"`
	}
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatal(err)
	}
	answers := map[string]bool{}
	for _, name := range table.Secret {
		answers[name] = true
	}
	for _, name := range table.Plain {
		if _, twice := answers[name]; twice {
			t.Fatalf("%q is in both lists", name)
		}
		answers[name] = false
	}
	if len(answers) < 200 {
		t.Fatalf("the table has %d names", len(answers))
	}
	return answers
}

func TestSecretNameRuleGivesTheAnswerOfTheTable(t *testing.T) {
	for name, secret := range secretNameTable(t) {
		if got := isSecretKeyName(name); got != secret {
			t.Errorf("%q: got %v, the table says %v", name, got, secret)
		}
	}
}

func TestCheckHoldsBackAValueUnderASecretNameOnly(t *testing.T) {
	for name, secret := range secretNameTable(t) {
		line, err := json.Marshal(map[string]string{name: "madeup1"})
		if err != nil {
			t.Fatal(err)
		}
		got := checkFile(append(line, '\n'))
		held := len(got.Unsure) == 1 && got.Unsure[0] == reasonPossible
		if held != secret || (!secret && len(got.Unsure) != 0) {
			t.Errorf("%q: unsure = %v, the table says secret = %v", name, got.Unsure, secret)
		}
	}
}

// jsonKeyInText is a JSON key inside a string of a test.
var jsonKeyInText = regexp.MustCompile(`"([^"\\]+)"\s*:`)

// TestEveryJSONKeyOfTheCheckTestsIsInTheTable reads the strings of the
// secret check tests. Each JSON key in them must be a name of the table,
// so the server's tests check the same name.
func TestEveryJSONKeyOfTheCheckTestsIsInTheTable(t *testing.T) {
	answers := secretNameTable(t)
	files, err := filepath.Glob("secret*_test.go")
	if err != nil || len(files) == 0 {
		t.Fatalf("no test files: %v", err)
	}
	for _, path := range files {
		file, err := parser.ParseFile(token.NewFileSet(), path, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		ast.Inspect(file, func(node ast.Node) bool {
			lit, ok := node.(*ast.BasicLit)
			if !ok || lit.Kind != token.STRING {
				return true
			}
			text, err := strconv.Unquote(lit.Value)
			if err != nil {
				return true
			}
			for _, m := range jsonKeyInText.FindAllStringSubmatch(text, -1) {
				if _, ok := answers[m[1]]; !ok {
					t.Errorf("%s: the key %q is not in testdata/secret_names.json", path, m[1])
				}
			}
			return true
		})
	}
}
