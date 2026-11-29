// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package cmd

import (
	"bytes"
	"context"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/evoila/meho/cli/internal/auth"
)

// testModeHealthBody is a health answer with the given yolo_mode value.
func testModeHealthBody(yoloMode string) []byte {
	return mustJSON(map[string]any{
		"operator":  map[string]any{"sub": "alice-sub", "email": "alice@example.com"},
		"vault":     map[string]any{"reachable": true, "read_ok": true},
		"db":        map[string]any{"migrated": true},
		"yolo_mode": yoloMode,
	})
}

// TestStatus_TestModeOnPrintsTheWarning: `meho status` warns on stderr
// when the health answer says yolo_mode is on, and only then.
func TestStatus_TestModeOnPrintsTheWarning(t *testing.T) {
	for _, tc := range []struct {
		yoloMode string
		want     bool
	}{{"on", true}, {"off", false}} {
		t.Run(tc.yoloMode, func(t *testing.T) {
			xdg := withTempXDG(t)
			url, _ := fakeBackplane(t, testModeHealthBody(tc.yoloMode), http.StatusOK)
			seedCreds(t, xdg, url, auth.StoredToken{
				BackplaneURL: url,
				AccessToken:  jwtMarker,
				Expiry:       time.Now().Add(time.Hour),
			})

			stdout, stderr, err := runStatus(t)
			if err != nil {
				t.Fatalf("status returned error: %v\nstderr:\n%s", err, stderr.String())
			}
			if got := strings.Count(stderr.String(), testModeWarning); got != map[bool]int{true: 1, false: 0}[tc.want] {
				t.Errorf("warning count %d on stderr:\n%s", got, stderr.String())
			}
			if strings.Contains(stdout.String(), testModeWarning) {
				t.Errorf("the warning belongs on stderr, not stdout:\n%s", stdout.String())
			}
		})
	}
}

// TestStatus_OldBackplanePrintsNoTestModeWarning: a health answer
// without the field prints no warning.
func TestStatus_OldBackplanePrintsNoTestModeWarning(t *testing.T) {
	xdg := withTempXDG(t)
	url, _ := fakeBackplane(t, healthBody(), http.StatusOK)
	seedCreds(t, xdg, url, auth.StoredToken{
		BackplaneURL: url,
		AccessToken:  jwtMarker,
		Expiry:       time.Now().Add(time.Hour),
	})

	_, stderr, err := runStatus(t)
	if err != nil {
		t.Fatalf("status returned error: %v", err)
	}
	if strings.Contains(stderr.String(), "test mode") {
		t.Errorf("an old answer must print no warning:\n%s", stderr.String())
	}
}

// TestLogin_CheckTestModeWarnsWhenOn: after a login, the check reads the
// health with the stored login and warns when yolo_mode is on. A refused
// health read prints nothing.
func TestLogin_CheckTestModeWarnsWhenOn(t *testing.T) {
	for _, tc := range []struct {
		name   string
		body   []byte
		status int
		want   bool
	}{
		{"on", testModeHealthBody("on"), http.StatusOK, true},
		{"off", testModeHealthBody("off"), http.StatusOK, false},
		{"refused", []byte(`{"detail":"forbidden"}`), http.StatusForbidden, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			xdg := withTempXDG(t)
			url, _ := fakeBackplane(t, tc.body, tc.status)
			seedCreds(t, xdg, url, auth.StoredToken{
				BackplaneURL: url,
				AccessToken:  jwtMarker,
				Expiry:       time.Now().Add(time.Hour),
			})
			store, err := auth.NewFileStore()
			if err != nil {
				t.Fatalf("NewFileStore: %v", err)
			}
			var out bytes.Buffer
			checkTestMode(context.Background(), http.DefaultClient, store, url, &out)
			if got := strings.Contains(out.String(), testModeWarning); got != tc.want {
				t.Errorf("warning printed = %v, want %v:\n%s", got, tc.want, out.String())
			}
		})
	}
}
