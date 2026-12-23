// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package cmd

import (
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// serverText matches the names the commands give the text of an answer.
var serverText = regexp.MustCompile(`(?i)body|^detail$`)

// TestEveryServerRefusalKeepsItsSentence reads the source of every
// command: an insufficient_role error made from an answer, and an
// unexpected_response error with the raw body of any answer (so also of a
// 403), must call WithRefusal. Without it the person reads a code or raw
// JSON instead of the sentence MEHO sent.
func TestEveryServerRefusalKeepsItsSentence(t *testing.T) {
	checked := 0
	err := filepath.WalkDir(".", func(path string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
			return err
		}
		fset := token.NewFileSet()
		file, err := parser.ParseFile(fset, path, nil, 0)
		if err != nil {
			return err
		}
		wrapped := map[ast.Expr]bool{}
		ast.Inspect(file, func(n ast.Node) bool {
			if sel, ok := n.(*ast.SelectorExpr); ok && sel.Sel.Name == "WithRefusal" {
				wrapped[sel.X] = true
			}
			call, ok := n.(*ast.CallExpr)
			if !ok || !needsRefusal(call) {
				return true
			}
			checked++
			if !wrapped[call] {
				t.Errorf("%s: add .WithRefusal(<status>, <body>) to this error", fset.Position(call.Pos()))
			}
			return true
		})
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if checked < 40 {
		t.Errorf("the check found only %d errors; did the command layout change?", checked)
	}
}

func needsRefusal(call *ast.CallExpr) bool {
	sel, ok := call.Fun.(*ast.SelectorExpr)
	if !ok {
		return false
	}
	if pkg, ok := sel.X.(*ast.Ident); !ok || pkg.Name != "output" {
		return false
	}
	// An error that never prints the status is for one other status only.
	text, status, body := false, false, false
	for _, arg := range call.Args {
		ast.Inspect(arg, func(n ast.Node) bool {
			switch node := n.(type) {
			case *ast.Ident:
				text = text || serverText.MatchString(node.Name)
			case *ast.SelectorExpr:
				status = status || node.Sel.Name == "StatusCode"
				body = body || node.Sel.Name == "Body"
			}
			return true
		})
	}
	return (sel.Sel.Name == "InsufficientRole" && text) || (sel.Sel.Name == "Unexpected" && status && body)
}
