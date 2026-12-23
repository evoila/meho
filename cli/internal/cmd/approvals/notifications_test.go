// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"bytes"
	"context"
	"fmt"
	"net/http"
	"strings"
	"testing"

	"github.com/evoila/meho/cli/internal/auth"
)

const (
	channelsPath = "/api/v1/approvals/chatops-channels"
	channelID    = "22222222-2222-2222-2222-222222222222"
	// Made-up address.
	webhookKey = "MadeUpSlackKey0123456789"
	webhookURL = "https://hooks.slack.com/services/T00MADEUP/B00MADEUP/" + webhookKey
)

func channelJSON(label string) map[string]any {
	return map[string]any{
		"id": channelID, "label": label, "provider": "slack", "enabled": true,
		"min_risk_level": nil, "created_at": "2026-12-22T10:00:00Z", "updated_at": "2026-12-22T10:00:00Z",
	}
}

// runNotifications runs one command and fails when the key is in its output.
func runNotifications(t *testing.T, routes map[string]mockHandler, stdin string, args ...string) (string, string, error) {
	t.Helper()
	srv := mockBackplane(t, routes)
	t.Cleanup(srv.Close)
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	store, err := auth.NewTokenStore()
	if err != nil {
		t.Fatalf("NewTokenStore: %v", err)
	}
	service, user := auth.KeyForBackplane(srv.URL)
	if err := store.Save(service, user, auth.StoredToken{AccessToken: "test-bearer", BackplaneURL: srv.URL}); err != nil {
		t.Fatalf("store.Save: %v", err)
	}
	cmd := newNotificationsCmd()
	var stdout, stderr bytes.Buffer
	cmd.SetOut(&stdout)
	cmd.SetErr(&stderr)
	cmd.SetIn(strings.NewReader(stdin))
	cmd.SetContext(context.Background())
	cmd.SetArgs(append(args, "--backplane", srv.URL))
	err = cmd.Execute()
	for _, text := range []string{stdout.String(), stderr.String()} {
		if strings.Contains(text, webhookKey) || strings.Contains(text, "hooks.slack.com") {
			t.Errorf("the output holds the webhook address:\n%s", text)
		}
	}
	return stdout.String(), stderr.String(), err
}

func TestNotificationsAddReadsTheAddressFromStdinOrEnv(t *testing.T) {
	for _, from := range []string{"stdin", "env"} {
		t.Run(from, func(t *testing.T) {
			var body map[string]any
			stdin := webhookURL + "\n"
			if from == "env" {
				t.Setenv(WebhookURLEnvVar, webhookURL)
				stdin = ""
			}
			out, _, err := runNotifications(t, map[string]mockHandler{
				"POST " + channelsPath: func(w http.ResponseWriter, r *http.Request) {
					body = readJSONBody[map[string]any](t, r)
					writeJSON(t, w, http.StatusCreated, channelJSON("Ops \x1b[31mroom"))
				},
			}, stdin, "add", "--label", "Ops room", "--provider", "slack", "--min-risk-level", "dangerous")
			if err != nil {
				t.Fatalf("add: %v", err)
			}
			if body["webhook_url"] != webhookURL || body["min_risk_level"] != "dangerous" || body["enabled"] != true {
				t.Errorf("unexpected request fields: %d", len(body))
			}
			if !strings.Contains(out, channelID) || !strings.Contains(out, "slack") || strings.Contains(out, "\x1b") {
				t.Errorf("unexpected output: %q", out)
			}
		})
	}
}

func TestNotificationsHasNoFlagForTheAddress(t *testing.T) {
	for _, args := range [][]string{
		{"add", "--label", "x", "--provider", "slack", "--webhook-url", "made-up"},
		{"add", "--label", "x", "--provider", "slack"}, // Empty stdin.
		{"update", channelID, "--new-webhook-url"},
		{"update", channelID},
		{"test", channelID, "--text", "made-up"},
	} {
		if _, _, err := runNotifications(t, nil, "", args...); err == nil {
			t.Errorf("%v: want an error", args)
		}
	}
	// An address pasted as the channel id is not repeated.
	if _, _, err := runNotifications(t, nil, "", "test", webhookURL); err == nil {
		t.Error("want an error for an address as the channel id")
	}
}

func TestNotificationsListReadsEveryPage(t *testing.T) {
	routes := map[string]mockHandler{
		"GET " + channelsPath: func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Query().Get("cursor") == "" {
				writeJSON(t, w, http.StatusOK, map[string]any{"items": []any{channelJSON("first")}, "next_cursor": "first"})
				return
			}
			writeJSON(t, w, http.StatusOK, map[string]any{"items": []any{channelJSON("second")}, "next_cursor": nil})
		},
	}
	out, _, err := runNotifications(t, routes, "", "list")
	if err != nil || !strings.Contains(out, "first") || !strings.Contains(out, "second") {
		t.Errorf("list: %v\n%s", err, out)
	}
}

func TestNotificationsListStopsWhenThePagesDoNotEnd(t *testing.T) {
	t.Run("same cursor", func(t *testing.T) {
		out, _, err := runNotifications(t, map[string]mockHandler{
			"GET " + channelsPath: func(w http.ResponseWriter, _ *http.Request) {
				writeJSON(t, w, http.StatusOK, map[string]any{"items": []any{}, "next_cursor": "same"})
			},
		}, "", "list")
		if err == nil || out != "" {
			t.Errorf("want error and empty stdout, got err=%v out=%q", err, out)
		}
	})
	t.Run("cursor cycle", func(t *testing.T) {
		out, _, err := runNotifications(t, map[string]mockHandler{
			"GET " + channelsPath: func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Query().Get("cursor") {
				case "":
					writeJSON(t, w, http.StatusOK, map[string]any{"items": []any{channelJSON("first")}, "next_cursor": "c1"})
				case "c1":
					writeJSON(t, w, http.StatusOK, map[string]any{"items": []any{channelJSON("second")}, "next_cursor": "c2"})
				default:
					writeJSON(t, w, http.StatusOK, map[string]any{"items": []any{}, "next_cursor": "c1"})
				}
			},
		}, "", "list")
		if err == nil || out != "" {
			t.Errorf("want error and empty stdout on cycle, got err=%v out=%q", err, out)
		}
	})
	t.Run("max pages cap", func(t *testing.T) {
		calls := 0
		out, _, err := runNotifications(t, map[string]mockHandler{
			"GET " + channelsPath: func(w http.ResponseWriter, _ *http.Request) {
				calls++
				writeJSON(t, w, http.StatusOK, map[string]any{"items": []any{}, "next_cursor": fmt.Sprintf("c%d", calls)})
			},
		}, "", "list")
		if err == nil || out != "" || calls != maxChannelListPages {
			t.Errorf("want error after %d pages and empty stdout, got calls=%d err=%v out=%q", maxChannelListPages, calls, err, out)
		}
	})
}

func TestNotificationsListRejectsMalformedPages(t *testing.T) {
	malformedBodies := map[string]string{
		"null":                `null`,
		"array":               `[]`,
		"primitive":           `"ok"`,
		"trailing_garbage":    `{"items": [], "next_cursor": null} {}`,
		"empty_object":        `{}`,
		"items_null":          `{"items": null, "next_cursor": null}`,
		"items_object":        `{"items": {}, "next_cursor": null}`,
		"missing_next_cursor": `{"items": []}`,
		"next_cursor_number":  `{"items": [], "next_cursor": 123}`,
		"next_cursor_bool":    `{"items": [], "next_cursor": true}`,
		"next_cursor_object":  `{"items": [], "next_cursor": {}}`,
		"next_cursor_array":   `{"items": [], "next_cursor": []}`,
		"item_null":           `{"items": [null], "next_cursor": null}`,
		"item_empty_object":   `{"items": [{}], "next_cursor": null}`,
	}
	for name, body := range malformedBodies {
		t.Run("validator/"+name, func(t *testing.T) {
			if err := validateChannelListPage([]byte(body)); err == nil {
				t.Errorf("validateChannelListPage(%s): want error, got nil", body)
			}
		})
		t.Run("first_page/"+name, func(t *testing.T) {
			out, _, err := runNotifications(t, map[string]mockHandler{
				"GET " + channelsPath: func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(body))
				},
			}, "", "list")
			if err == nil || out != "" {
				t.Errorf("first page %s: want error and empty stdout, got err=%v out=%q", name, err, out)
			}
		})
	}
	for _, tc := range []struct {
		name string
		body string
	}{
		{"null", `null`},
		{"empty_object", `{}`},
		{"missing_next_cursor", `{"items": []}`},
		{"items_null", `{"items": null, "next_cursor": null}`},
		{"next_cursor_number", `{"items": [], "next_cursor": 123}`},
		{"item_null", `{"items": [null], "next_cursor": null}`},
		{"item_empty_object", `{"items": [{}], "next_cursor": null}`},
	} {
		t.Run("second_page/"+tc.name, func(t *testing.T) {
			out, _, err := runNotifications(t, map[string]mockHandler{
				"GET " + channelsPath: func(w http.ResponseWriter, r *http.Request) {
					if r.URL.Query().Get("cursor") == "" {
						writeJSON(t, w, http.StatusOK, map[string]any{"items": []any{channelJSON("first-page-row")}, "next_cursor": "c2"})
						return
					}
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(tc.body))
				},
			}, "", "list")
			if err == nil {
				t.Fatalf("second page %s: want error, got nil (stdout=%q)", tc.name, out)
			}
			if out != "" || strings.Contains(out, "first-page-row") {
				t.Errorf("second page %s: must not print page-1 rows on failure, got stdout=%q", tc.name, out)
			}
		})
	}
}

func TestNotificationsAddRejectsOversizedStdin(t *testing.T) {
	oversized := webhookURL + "/" + strings.Repeat("a", maxWebhookURLStdinBytes) + "\n"
	out, _, err := runNotifications(t, nil, oversized, "add", "--label", "Ops room", "--provider", "slack")
	if err == nil || out != "" {
		t.Errorf("oversized stdin: want error and empty stdout, got err=%v out=%q", err, out)
	}
}

func TestNotificationsRejectsMalformedSingleResponses(t *testing.T) {
	malformedChannelBodies := map[string]string{
		"null":         `null`,
		"empty_object": `{}`,
		"zero_uuid":    `{"id":"00000000-0000-0000-0000-000000000000","label":"Ops","provider":"slack","enabled":true,"min_risk_level":null,"created_at":"2026-12-22T10:00:00Z","updated_at":"2026-12-22T10:00:00Z"}`,
		"missing_risk": `{"id":"22222222-2222-2222-2222-222222222222","label":"Ops","provider":"slack","enabled":true,"created_at":"2026-12-22T10:00:00Z","updated_at":"2026-12-22T10:00:00Z"}`,
	}
	cases := []struct {
		name   string
		route  string
		status int
		stdin  string
		args   []string
	}{
		{"show", "GET " + channelsPath + "/" + channelID, http.StatusOK, "", []string{"show", channelID}},
		{"add", "POST " + channelsPath, http.StatusCreated, webhookURL + "\n", []string{"add", "--label", "Ops room", "--provider", "slack"}},
		{"update", "PATCH " + channelsPath + "/" + channelID, http.StatusOK, "", []string{"update", channelID, "--enabled=false"}},
	}
	for _, tc := range cases {
		for bodyName, body := range malformedChannelBodies {
			t.Run(tc.name+"/"+bodyName, func(t *testing.T) {
				out, _, err := runNotifications(t, map[string]mockHandler{
					tc.route: func(w http.ResponseWriter, _ *http.Request) {
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(tc.status)
						_, _ = w.Write([]byte(body))
					},
				}, tc.stdin, tc.args...)
				if err == nil || out != "" {
					t.Errorf("%s (%s): want error and empty stdout, got err=%v out=%q", tc.name, bodyName, err, out)
				}
			})
		}
	}
	testRoute := "POST " + channelsPath + "/" + channelID + "/test"
	for bodyName, body := range map[string]string{
		"null":               `null`,
		"empty_object":       `{}`,
		"missing_channel_id": `{"delivered": true}`,
		"wrong_channel_id":   `{"channel_id": "33333333-3333-3333-3333-333333333333", "delivered": true}`,
		"delivered_null":     `{"channel_id": "` + channelID + `", "delivered": null}`,
	} {
		t.Run("test/"+bodyName, func(t *testing.T) {
			out, _, err := runNotifications(t, map[string]mockHandler{
				testRoute: func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(body))
				},
			}, "", "test", channelID)
			if err == nil || out != "" {
				t.Errorf("test (%s): want error and empty stdout, got err=%v out=%q", bodyName, err, out)
			}
		})
	}
}

func TestNotificationsUpdateSendsOnlyWhatIsNamed(t *testing.T) {
	var body map[string]any
	_, _, err := runNotifications(t, map[string]mockHandler{
		"PATCH " + channelsPath + "/" + channelID: func(w http.ResponseWriter, r *http.Request) {
			body = readJSONBody[map[string]any](t, r)
			writeJSON(t, w, http.StatusOK, channelJSON("Ops room"))
		},
	}, "", "update", channelID, "--enabled=false", "--min-risk-level", "all")
	if err != nil {
		t.Fatalf("update: %v", err)
	}
	level, sent := body["min_risk_level"]
	if len(body) != 2 || body["enabled"] != false || !sent || level != nil {
		t.Errorf("body = %v, want only enabled=false and min_risk_level=null", body)
	}
}

func TestNotificationsDeleteAsksFirst(t *testing.T) {
	calls := 0
	routes := map[string]mockHandler{
		"DELETE " + channelsPath + "/" + channelID: func(w http.ResponseWriter, _ *http.Request) {
			calls++
			w.WriteHeader(http.StatusNoContent)
		},
	}
	if out, _, err := runNotifications(t, routes, "no\n", "delete", channelID); err != nil || calls != 0 || !strings.Contains(out, "not deleted") {
		t.Errorf("answer no: err=%v calls=%d out=%q", err, calls, out)
	}
	if _, _, err := runNotifications(t, routes, "yes\n", "delete", channelID); err != nil || calls != 1 {
		t.Errorf("answer yes: err=%v calls=%d", err, calls)
	}
}

func TestNotificationsTestReportsTheResult(t *testing.T) {
	path := "POST " + channelsPath + "/" + channelID + "/test"
	out, _, err := runNotifications(t, map[string]mockHandler{
		path: func(w http.ResponseWriter, r *http.Request) {
			if r.ContentLength > 0 {
				t.Error("the test sends a body")
			}
			writeJSON(t, w, http.StatusOK, map[string]any{"channel_id": channelID, "delivered": true})
		},
	}, "", "test", channelID)
	if err != nil || !strings.Contains(out, "delivered") {
		t.Errorf("test: %v %q", err, out)
	}
	for status, want := range map[int]string{
		http.StatusForbidden:           "human_principal_required",
		http.StatusNotFound:            "chatops_channel_not_found",
		http.StatusUnprocessableEntity: "protected_address",
		http.StatusBadGateway:          "webhook_not_delivered",
	} {
		out, errOut, err := runNotifications(t, map[string]mockHandler{
			path: func(w http.ResponseWriter, _ *http.Request) {
				writeJSON(t, w, status, map[string]any{"detail": want})
			},
		}, "", "test", channelID)
		if err == nil || !strings.Contains(errOut, want) || strings.Contains(out, "delivered") {
			t.Errorf("status %d: err=%v out=%q stderr=%q", status, err, out, errOut)
		}
	}
}
