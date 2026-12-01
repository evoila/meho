// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package api

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/evoila/meho/cli/internal/auth"
)

const healthBody = `{
    "operator": {"sub": "x", "email": null, "name": null},
    "vault": {"reachable": true, "read_ok": true, "detail": null},
    "db": {"migrated": true}
}`

// newRedirectTestClient builds an AuthedClient for backplaneURL with a
// made-up stored token and the given http.Client.
func newRedirectTestClient(t *testing.T, backplaneURL string, hc *http.Client) *AuthedClient {
	t.Helper()
	store := &inMemoryStore{}
	service, user := auth.KeyForBackplane(backplaneURL)
	_ = store.Save(service, user, auth.StoredToken{
		BackplaneURL: backplaneURL,
		AccessToken:  "test-bearer-marker",
		Expiry:       time.Now().Add(time.Hour),
	})
	client, err := NewAuthedClient(context.Background(), backplaneURL,
		AuthedClientOptions{Store: store, HTTPClient: hc})
	if err != nil {
		t.Fatalf("NewAuthedClient: %v", err)
	}
	return client
}

// authRecorder records the Authorization header of every request a
// test server gets.
type authRecorder struct {
	mu   sync.Mutex
	seen []string
}

func (a *authRecorder) add(v string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.seen = append(a.seen, v)
}

func (a *authRecorder) all() []string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return append([]string(nil), a.seen...)
}

// TestAuthedClient_RedirectToAnotherPort_SendsNoToken: two servers on
// one host, on two ports. The first answers with a redirect to the
// second. The call stops with an error, and the second server never
// gets the token.
func TestAuthedClient_RedirectToAnotherPort_SendsNoToken(t *testing.T) {
	second := &authRecorder{}
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		second.add(r.Header.Get("Authorization"))
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(healthBody))
	}))
	defer other.Close()
	first := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, other.URL+r.URL.Path, http.StatusTemporaryRedirect)
	}))
	defer first.Close()

	client := newRedirectTestClient(t, first.URL, first.Client())
	_, err := client.GetHealth(context.Background())
	if err == nil {
		t.Fatal("GetHealth: want an error for the redirect to another port, got none")
	}
	if !strings.Contains(err.Error(), other.URL) || !strings.Contains(err.Error(), first.URL) {
		t.Errorf("error %q should name both addresses (%s and %s)", err, first.URL, other.URL)
	}
	if strings.Contains(err.Error(), "test-bearer-marker") {
		t.Errorf("error %q holds the token", err)
	}
	for _, got := range second.all() {
		if got != "" {
			t.Errorf("the second server got Authorization %q", got)
		}
	}
}

// TestAuthedClient_RedirectToSameAddress_KeepsToken: a redirect to the
// same scheme, host and port still works and keeps the token.
func TestAuthedClient_RedirectToSameAddress_KeepsToken(t *testing.T) {
	rec := &authRecorder{}
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/health", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("moved") == "" {
			http.Redirect(w, r, "/api/v1/health?moved=1", http.StatusTemporaryRedirect)
			return
		}
		rec.add(r.Header.Get("Authorization"))
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(healthBody))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	client := newRedirectTestClient(t, srv.URL, srv.Client())
	resp, err := client.GetHealth(context.Background())
	if err != nil {
		t.Fatalf("GetHealth: %v", err)
	}
	if resp.StatusCode() != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode())
	}
	got := rec.all()
	if len(got) != 1 || got[0] != "Bearer test-bearer-marker" {
		t.Errorf("Authorization after the redirect = %q, want the token once", got)
	}
}

// fakeRedirectTransport answers the first address with a 307 to
// target, and every other address with a health answer. It records
// the address and the Authorization header of each request.
type fakeRedirectTransport struct {
	from, target string
	mu           sync.Mutex
	seen         map[string]string
}

func (f *fakeRedirectTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	addr := r.URL.Scheme + "://" + r.URL.Host + r.URL.Path
	f.mu.Lock()
	if f.seen == nil {
		f.seen = map[string]string{}
	}
	f.seen[addr] = r.Header.Get("Authorization")
	f.mu.Unlock()
	if addr == f.from {
		return &http.Response{
			StatusCode: http.StatusTemporaryRedirect,
			Header:     http.Header{"Location": []string{f.target}},
			Body:       http.NoBody,
			Request:    r,
		}, nil
	}
	return &http.Response{
		StatusCode: http.StatusOK,
		Header:     http.Header{"Content-Type": []string{"application/json"}},
		Body:       io.NopCloser(strings.NewReader(healthBody)),
		Request:    r,
	}, nil
}

// TestAuthedClient_RedirectToOtherAddress_Table: a redirect that
// changes the scheme (https to http on the same host), the port, or
// goes to a sub-domain stops before the token goes there. Changes
// that keeps the address (the default port written
// out) keeps the token.
func TestAuthedClient_RedirectToOtherAddress_Table(t *testing.T) {
	const base = "https://meho.example.test"
	cases := []struct {
		name     string
		target   string
		wantStop bool
	}{
		{"https to http, same host", "http://meho.example.test/api/v1/health", true},
		{"another port", "https://meho.example.test:8443/api/v1/health", true},
		{"sub-domain", "https://api.meho.example.test/api/v1/health", true},
		{"same address, default port written out", "https://meho.example.test:443/api/v1/health2", false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			tr := &fakeRedirectTransport{from: base + "/api/v1/health", target: tc.target}
			client := newRedirectTestClient(t, base, &http.Client{Transport: tr})
			_, err := client.GetHealth(context.Background())
			if tc.wantStop {
				if err == nil || !strings.Contains(err.Error(), "only to "+base) {
					t.Fatalf("GetHealth: err = %v, want the redirect error", err)
				}
				for addr, got := range tr.seen {
					if addr != tr.from && got != "" {
						t.Errorf("%s got Authorization %q", addr, got)
					}
				}
				return
			}
			if err != nil {
				t.Fatalf("GetHealth: %v", err)
			}
			if len(tr.seen) != 2 {
				t.Fatalf("requests = %v, want the first and the redirect", tr.seen)
			}
			for addr, got := range tr.seen {
				if got != "Bearer test-bearer-marker" {
					t.Errorf("%s got Authorization %q, want the token", addr, got)
				}
			}
		})
	}
}

// TestAuthedClient_HTTPClient_HandBuiltRequestUsesTheRule: requests
// that a command builds by hand on HTTPClient() follow the same rule.
func TestAuthedClient_HTTPClient_HandBuiltRequestUsesTheRule(t *testing.T) {
	const base = "https://meho.example.test"
	tr := &fakeRedirectTransport{from: base + "/api/v1/x", target: "https://meho.example.test:9443/api/v1/x"}
	client := newRedirectTestClient(t, base, &http.Client{Transport: tr})
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, base+"/api/v1/x", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+client.AccessToken())
	resp, err := client.HTTPClient().Do(req)
	if err == nil {
		_ = resp.Body.Close()
		t.Fatal("Do: want the redirect error, got none")
	}
	if got := tr.seen["https://meho.example.test:9443/api/v1/x"]; got != "" {
		t.Errorf("the other port got Authorization %q", got)
	}
}

// TestNewAuthedClient_KeepsCallersRedirectPolicy: the caller's client
// is not changed, and its own redirect policy still runs.
func TestNewAuthedClient_KeepsCallersRedirectPolicy(t *testing.T) {
	const base = "https://meho.example.test"
	tr := &fakeRedirectTransport{from: base + "/api/v1/health", target: base + "/api/v1/health2"}
	innerCalls := 0
	hc := &http.Client{
		Transport: tr,
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
			innerCalls++
			return http.ErrUseLastResponse
		},
	}
	client := newRedirectTestClient(t, base, hc)
	if hc.CheckRedirect == nil || client.HTTPClient() == hc {
		t.Fatal("NewAuthedClient changed or reused the caller's http.Client")
	}
	resp, err := client.GetHealth(context.Background())
	if err != nil {
		t.Fatalf("GetHealth: %v", err)
	}
	if resp.StatusCode() != http.StatusTemporaryRedirect || innerCalls != 1 {
		t.Errorf("status = %d, inner calls = %d; want the caller's policy to stop at the 307", resp.StatusCode(), innerCalls)
	}
}

// TestNewAuthedClient_StopsAfterTenRedirects: without a policy of the
// caller, a loop of redirects to the same address stops, as in
// net/http.
func TestNewAuthedClient_StopsAfterTenRedirects(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, r.URL.Path, http.StatusTemporaryRedirect)
	}))
	defer srv.Close()
	client := newRedirectTestClient(t, srv.URL, srv.Client())
	_, err := client.GetHealth(context.Background())
	if err == nil || !strings.Contains(err.Error(), "stopped after 10 redirects") {
		t.Fatalf("GetHealth: err = %v, want the redirect limit", err)
	}
}
