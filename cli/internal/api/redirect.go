// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package api

import (
	"fmt"
	"net/http"
	"net/url"
	"strings"
)

// maxRedirects is how many redirects one request may follow, the same
// as the default policy of net/http.
const maxRedirects = 10

// withSameAddressRedirects returns a copy of c whose requests send the
// Authorization header only to the scheme, host and port of the first
// request of a call. When a redirect goes to another scheme, host or
// port and the next request would carry the header, the call stops
// with an error that names both addresses. A redirect to the same
// address keeps the header. A nil c means http.DefaultClient. A
// redirect policy already set on c runs after this check.
//
// The call stops instead of going on without the header: the request
// without a token would get a 401, and the 401 would start a token
// refresh that cannot help. The error tells the person which address
// to use.
func withSameAddressRedirects(c *http.Client) *http.Client {
	if c == nil {
		c = http.DefaultClient
	}
	inner := c.CheckRedirect
	clone := *c
	clone.CheckRedirect = func(req *http.Request, via []*http.Request) error {
		if len(via) > 0 && req.Header.Get("Authorization") != "" {
			first := via[0].URL
			if !sameAddress(first, req.URL) {
				return fmt.Errorf("meho: the server answered with a redirect to %s; "+
					"the command line sends the access token only to %s, the address it was given. "+
					"Use the address the redirect names in the MEHO URL, or fix the redirect on the server",
					addressOf(req.URL), addressOf(first))
			}
		}
		if inner != nil {
			return inner(req, via)
		}
		if len(via) >= maxRedirects {
			return fmt.Errorf("stopped after %d redirects", maxRedirects)
		}
		return nil
	}
	return &clone
}

// sameAddress reports whether a and b have the same scheme, host and
// port. A missing port counts as the default port of the scheme.
func sameAddress(a, b *url.URL) bool {
	return strings.EqualFold(a.Scheme, b.Scheme) &&
		strings.EqualFold(a.Hostname(), b.Hostname()) &&
		portOf(a) == portOf(b)
}

// portOf returns the port of u, or the default port of its scheme
// when u names none.
func portOf(u *url.URL) string {
	if p := u.Port(); p != "" {
		return p
	}
	switch strings.ToLower(u.Scheme) {
	case "https":
		return "443"
	case "http":
		return "80"
	}
	return ""
}

// addressOf returns the scheme, host and port of u, without the path,
// the query or any user info.
func addressOf(u *url.URL) string {
	return strings.ToLower(u.Scheme) + "://" + u.Host
}
