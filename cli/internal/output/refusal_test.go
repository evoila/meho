// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package output

import (
	"bytes"
	"errors"
	"net/http"
	"strings"
	"testing"
)

const (
	readerSentence = "You have the Reader role. A Reader cannot ask for changes."
	readerBody     = `{"detail":"insufficient_role","message":"` + readerSentence + `"}`
)

func TestWithRefusalText(t *testing.T) {
	cases := []struct {
		name string
		err  *StructuredError
		want string
	}{
		{"detail is the code", InsufficientRole("insufficient_role").WithRefusal(http.StatusForbidden, readerBody),
			"meho: insufficient_role: " + readerSentence},
		{"detail is the raw body", InsufficientRole(readerBody).WithRefusal(http.StatusForbidden, " "+readerBody+"\n"),
			"meho: insufficient_role: " + readerSentence},
		{"raw body inside a longer detail",
			Unexpected("call https://meho.test: HTTP 403: "+readerBody).WithRefusal(http.StatusForbidden, readerBody),
			"meho: unexpected_response: call https://meho.test: HTTP 403: insufficient_role: " + readerSentence},
		{"detail with advice", InsufficientRole("insufficient_role: ask an admin").WithRefusal(http.StatusForbidden, readerBody),
			"meho: insufficient_role: insufficient_role: ask an admin: " + readerSentence},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := tc.err.Error(); got != tc.want {
				t.Errorf("got  %q\nwant %q", got, tc.want)
			}
		})
	}
}

func TestWithRefusalLeavesOtherAnswersAlone(t *testing.T) {
	for name, tc := range map[string]struct {
		status int
		body   string
	}{
		"no message":        {http.StatusForbidden, `{"detail":"operator_required"}`},
		"empty message":     {http.StatusForbidden, `{"detail":"insufficient_role","message":" "}`},
		"message no string": {http.StatusForbidden, `{"detail":"insufficient_role","message":{"a":1}}`},
		"detail object":     {http.StatusForbidden, `{"detail":{"message":"x"},"message":"y"}`},
		"not json":          {http.StatusForbidden, "<html>"},
		"empty body":        {http.StatusForbidden, ""},
		"null":              {http.StatusForbidden, "null"},
		"another status":    {http.StatusConflict, readerBody},
	} {
		t.Run(name, func(t *testing.T) {
			err := InsufficientRole(tc.body).WithRefusal(tc.status, tc.body)
			if *err != *InsufficientRole(tc.body) {
				t.Errorf("the error changed: %+v", *err)
			}
		})
	}
}

func TestWithRefusalEscapesControlCharactersAndKeepsTheExitCode(t *testing.T) {
	body := `{"detail":"insufficient_role","message":"no\u001b[31m"}`
	var stderr bytes.Buffer
	err := RenderError(&stderr, InsufficientRole("insufficient_role").WithRefusal(http.StatusForbidden, body), false)
	var coder ExitCoder
	if !errors.As(err, &coder) || coder.ExitCode() != ExitInsufficientRole {
		t.Errorf("exit code changed: %v", err)
	}
	if strings.Contains(stderr.String(), "\x1b") || !strings.Contains(stderr.String(), "[31m") {
		t.Errorf("control characters must be shown escaped: %q", stderr.String())
	}
}
