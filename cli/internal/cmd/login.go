// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package cmd

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"path/filepath"
	"slices"
	"time"

	"github.com/spf13/cobra"
	"golang.org/x/oauth2"

	"github.com/evoila/meho/cli/internal/auth"
	"github.com/evoila/meho/cli/internal/backplane"
	"github.com/evoila/meho/cli/internal/migrate"
)

// newLoginCmd returns the `meho login` subcommand. The cobra surface
// stays thin — argument parsing, flag wiring, IO routing — so the
// flow logic lives in internal/auth/ where it's straightforward to
// unit-test without a cobra harness.
//
// G2.6-T2 ships device-code flow only. Refresh tokens (v0.2),
// browser auto-launch (deferred per task body), and logout (#45's
// successor — not in scope for this Task) deliberately stay out.
func newLoginCmd() *cobra.Command {
	var (
		issuerOverride    string
		clientIDOverride  string
		scopes            []string
		offline           bool
		insecureAllowHTTP bool
		resolveEntries    []string
		printToken        bool
		caFile            string
	)

	cmd := &cobra.Command{
		Use:   "login <backplane-url>",
		Short: "Authenticate against the MEHO backplane via Keycloak device-code flow",
		Long: "login starts the OAuth 2.0 Device Authorization Grant (RFC 8628) " +
			"against the backplane's configured Keycloak realm.\n\n" +
			"The CLI prints an address and a short code. " +
			"Open the address on any device with a browser, enter the code, " +
			"and sign in. If the page asks you to grant access, click Yes. " +
			"No browser opens on the machine where the CLI runs. " +
			"login then stores the resulting access token in the " +
			"OS keyring (Keychain on macOS, Secret Service on Linux, Wincred " +
			"on Windows) and falls back to a 0600-mode credentials file at " +
			"$XDG_CONFIG_HOME/meho/credentials.json on headless hosts.\n\n" +
			"Credential-store fallback: macOS Keychain caps a single value at " +
			"~4 KiB, which a full OIDC token bundle can exceed. When the " +
			"keyring rejects the token by size, the CLI transparently writes " +
			"to the credentials file instead and the success message names " +
			"that backend. Set MEHO_KEYRING_DISABLE=1 to force the file " +
			"backend unconditionally (useful on shared dev hosts where the " +
			"keyring belongs to another session, or in CI).\n\n" +
			"Staying logged in: by default login asks for a long login " +
			"(the OIDC `offline_access` scope). The CLI then renews the " +
			"login by itself. On MEHO's built-in login server it ends after " +
			"48 hours without use, or after 7 days at most. Pass " +
			"--offline=false for a short login that ends at the realm's SSO " +
			"idle timeout (1 hour on a realm the MEHO chart created new; an " +
			"older realm or a realm made by hand keeps its own limit, and " +
			"Keycloak's default is 30 minutes). When the login " +
			"server does not offer `offline_access` to the meho-cli client " +
			"(an older realm), login retries without it and prints one line " +
			"that says how an admin fixes the realm.\n\n" +
			"Discovery: by default the CLI fetches the backplane's auth-config " +
			"endpoint at <backplane-url>/api/v1/auth-config to learn the realm " +
			"issuer and the public device-code client_id. Pass --issuer and/or " +
			"--client-id to skip discovery or override either half (e.g. when " +
			"the backplane URL isn't reachable on the operator's network but " +
			"the IdP is).\n\n" +
			"Version check: after login the CLI reads <backplane-url>/version " +
			"and prints a one-line warning on stderr when the CLI and the " +
			"backplane versions are too far apart (supported: same minor " +
			"version, or the CLI one minor version behind).\n\n" +
			"Split-DNS escape hatch: on workstations where the system resolver " +
			"can reach the backplane host but returns NXDOMAIN for the Keycloak " +
			"host (a common VPN split-DNS quirk), pass --resolve " +
			"<host>:<port>:<ip> to pin that host to a known IP for the duration " +
			"of the flow. The format mirrors `curl --resolve`; repeat the flag " +
			"for multiple hosts. The pinned IP is only used at connect time — " +
			"the original hostname is still sent as the TLS SNI and Host header, " +
			"so certificate validation is unchanged. Example: " +
			"`meho login https://<backplane> --resolve kc.example.com:443:10.0.0.5`.",
		Args:         cobra.ExactArgs(1),
		SilenceUsage: true,
		RunE: func(cmd *cobra.Command, args []string) error {
			// Normalise + enforce transport security before any
			// network call. https is required by default so the
			// bearer token minted below is never sent in the clear;
			// --insecure-allow-http opts a loopback backplane out
			// (see NormaliseURLAllowHTTP).
			backplaneURL, err := backplane.NormaliseURLAllowHTTP(args[0], insecureAllowHTTP)
			if err != nil {
				return err
			}

			// Trust --ca-file before the client below is built: that
			// client may be a clone of the default transport.
			caPath, err := trustLoginCA(caFile)
			if err != nil {
				return err
			}

			// Parse any --resolve host:port:ip overrides and build the
			// HTTP client the whole flow shares. When no override is
			// supplied this is http.DefaultClient, so the common path is
			// unchanged; when one is, the same pinned-dial transport is
			// threaded through auth-config discovery, OIDC discovery, and
			// the device-code/token endpoints alike (AC #2 — the knob
			// must reach every call site, not just discovery).
			overrides, err := auth.ParseResolveEntries(resolveEntries)
			if err != nil {
				return err
			}
			httpClient := auth.HTTPClientWithOverrides(overrides)

			// Discovery and auth-config fetches honour the ambient
			// `cmd.Context()` deadline: those are short, bounded HTTP
			// calls that should fail fast if the network is wedged.
			// Only the interactive device-flow wait below detaches
			// from that ambient context (see NewDeviceFlowContext) —
			// without that split, a wrapping CI step or bash-tool
			// deadline would silently truncate the operator's
			// approval window and `context deadline exceeded` would
			// be misattributed to the device code itself
			// (Initiative G0.9.1, Wall #4).
			parentCtx := cmd.Context()

			// Resolve auth config. Override flags win; otherwise hit
			// the backplane's discovery endpoint. The override path
			// stays useful when the backplane URL isn't reachable on
			// the operator's network (locked-down VPN, intermediate
			// firewall) but the IdP is — meho login can still
			// complete by skipping discovery via both --issuer and
			// --client-id.
			cfg, err := resolveAuthConfig(parentCtx, httpClient, backplaneURL, issuerOverride, clientIDOverride)
			if err != nil {
				return err
			}

			doc, err := auth.FetchDiscoveryFromRealm(parentCtx, httpClient, cfg.Issuer)
			if err != nil {
				// OIDC discovery hits the Keycloak host, not the
				// backplane. A DNS failure here is the split-DNS case
				// the --resolve flag exists for; name the host that
				// failed (distinct from the backplane-side auth-config
				// error above) and point at the escape hatch.
				return hintKeycloakResolution(err, cfg.Issuer)
			}

			store, err := auth.NewTokenStore()
			if err != nil {
				return err
			}

			// Prompter renders the verification URL + user code for
			// the operator. Output discipline: a prompt is not an
			// error, so by default it goes to stdout (per Goal #11 §5,
			// matching `gh auth login` / `flux bootstrap`). Under
			// --print-token, stdout is reserved exclusively for the
			// freshly minted access token so a subshell capture
			// (`TOKEN=$(meho login --print-token <url>)`) sees only the
			// credential; every operator-facing line — this prompt, the
			// success message, the migration nudge — is diverted to
			// stderr. This mirrors status.go's redaction posture: the
			// live bearer never reaches stdout unless the operator asks
			// for exactly it.
			out := cmd.OutOrStdout()
			errOut := cmd.ErrOrStderr()
			humanOut := humanWriter(out, errOut, printToken)
			prompter := stdoutPrompter(humanOut)

			// Build the detached device-flow context. Inherits values
			// from parentCtx (so future oauth2.HTTPClient injections
			// at this layer would still ride through), drops the
			// parent's deadline (so a short wrapper deadline can't
			// truncate the approval wait), and re-attaches
			// SIGINT/SIGTERM cancellation + a PollTimeout cap.
			flowCtx, cancelFlow := auth.NewDeviceFlowContext(parentCtx)
			defer cancelFlow()

			result, err := deviceLogin(flowCtx, doc, cfg.ClientID, auth.DeviceFlowOptions{
				HTTPClient:    httpClient,
				Scopes:        scopes,
				Prompter:      prompter,
				ParentContext: parentCtx,
			}, offline, errOut)
			if err != nil {
				// The device-authorization and token endpoints also live
				// on the Keycloak host, so the same split-DNS hint
				// applies to a resolution failure here.
				return hintKeycloakResolution(err, cfg.Issuer)
			}

			stored := auth.ConvertOAuthToken(result.Token, backplaneURL, result.Issuer, cfg.ClientID)
			service, user := auth.KeyForContext(parentCtx, backplaneURL)
			if err := store.Save(service, user, stored); err != nil {
				return fmt.Errorf("token obtained but storage failed: %w", err)
			}

			saveLoginConfig(humanOut, errOut, backplaneURL, caPath)

			fmt.Fprintf(humanOut, "Logged in to %s; token stored in %s.\n", backplaneURL, store.Describe())
			if profile := auth.ProfileFrom(parentCtx); profile != auth.DefaultProfile {
				fmt.Fprintf(humanOut, "Profile: %s. Use it with `meho --profile %s <command>` or MEHO_PROFILE=%s.\n", profile, profile, profile)
			}
			printLoginChecks(parentCtx, httpClient, backplaneURL, errOut)
			printMigrationNudge(humanOut)

			// --print-token contract: the freshly minted bearer is the
			// only thing written to real stdout, so it can be captured
			// with `TOKEN=$(meho login --print-token <url>)`.
			// printAccessToken is the sole writer to stdout on this path.
			if printToken {
				printAccessToken(out, stored.AccessToken)
			}
			return nil
		},
	}

	cmd.Flags().StringVar(&issuerOverride, "issuer", "",
		"Keycloak realm issuer URL (auto-discovered from the backplane when blank)")
	cmd.Flags().StringVar(&clientIDOverride, "client-id", "",
		"OAuth client_id to use for the device-code flow (auto-discovered when blank)")
	cmd.Flags().StringSliceVar(&scopes, "scope", nil,
		"OAuth scopes to request (default: openid). Repeat or comma-separate for multiple.")
	cmd.Flags().BoolVar(&offline, "offline", true,
		"ask for a long login that renews itself (adds the OIDC "+
			"`offline_access` scope). On by default; --offline=false asks "+
			"for a short login that ends at the realm's SSO idle timeout. "+
			"When the login server refuses the scope, login retries without "+
			"it. The refresh token is stored like any credential (OS keyring "+
			"first, 0600 file fallback) — treat it as a long-lived secret")
	cmd.Flags().BoolVar(&insecureAllowHTTP, "insecure-allow-http", false,
		"permit a plaintext http:// backplane URL for a localhost backplane only "+
			"(local-dev convenience; the bearer token is sent in the clear — never use against a remote host)")
	cmd.Flags().StringSliceVar(&resolveEntries, "resolve", nil,
		"pin a host to an IP for the flow, mirroring `curl --resolve <host>:<port>:<ip>` "+
			"(split-DNS escape hatch when the Keycloak host doesn't resolve). Repeat for multiple hosts. "+
			"TLS SNI/Host use the real hostname, so certificate validation is unaffected")
	cmd.Flags().BoolVar(&printToken, "print-token", false,
		"after a successful login, print ONLY the access token to stdout (every other line — the "+
			"device-code prompt, the success message, warnings — goes to stderr) so it can be captured "+
			"with 'TOKEN=$(meho login --print-token <backplane-url>)'. WARNING: the value is a live bearer "+
			"credential — never log it or paste it into shared channels")
	cmd.Flags().StringVar(&caFile, "ca-file", "",
		"PEM file with the CA to trust for this backplane, next to the system roots: ca.crt of the "+
			"<release>-core-ca ConfigMap on a fresh install, or the customer's CA. Later commands against this backplane keep using it")
	return cmd
}

// trustLoginCA trusts --ca-file for this process and returns its
// absolute path for the config file, so a later command run from
// another folder still finds it. An empty flag does nothing.
func trustLoginCA(caFile string) (string, error) {
	if caFile == "" {
		return "", nil
	}
	path, err := filepath.Abs(caFile)
	if err != nil {
		return "", fmt.Errorf("--ca-file: %w", err)
	}
	if err := auth.TrustCAFile(path); err != nil {
		return "", fmt.Errorf("--ca-file: %w", err)
	}
	return path, nil
}

// offlineFallbackNote is the one line `meho login` prints when the
// login server refuses `offline_access` and the login goes on without it.
const offlineFallbackNote = "note: the login server does not offer a long login " +
	"(offline_access) to this client, so this login ends after a short time " +
	"without use (30 minutes on a default Keycloak). To fix it, an admin " +
	"upgrades MEHO, or runs `meho admin keycloak bootstrap-clients` on a " +
	"Keycloak that MEHO does not install."

// deviceLogin runs the device flow. With offline it also asks for
// `offline_access` (and `openid`, so the session stays an OIDC
// session), unless --scope already names it. When the login server
// answers `invalid_scope` to a scope this function added (a realm
// whose meho-cli client does not offer it), it prints
// offlineFallbackNote to errOut and runs the flow again without it.
// The device prompt is shown only after the server accepts the
// request, so the person sees one prompt.
func deviceLogin(ctx context.Context, doc *auth.DiscoveryDocument, clientID string, opts auth.DeviceFlowOptions, offline bool, errOut io.Writer) (*auth.LoginResult, error) {
	short := opts.Scopes
	if !offline || slices.Contains(short, "offline_access") {
		return auth.RunDeviceFlow(ctx, doc, clientID, opts)
	}
	if len(short) == 0 {
		short = []string{"openid"}
	}
	opts.Scopes = append(slices.Clone(short), "offline_access")
	result, err := auth.RunDeviceFlow(ctx, doc, clientID, opts)
	if err == nil || !auth.IsInvalidScope(err) {
		return result, err
	}
	fmt.Fprintln(errOut, offlineFallbackNote)
	opts.Scopes = short
	return auth.RunDeviceFlow(ctx, doc, clientID, opts)
}

// hintKeycloakResolution rewraps err when it was caused by DNS
// resolution failing against the Keycloak host. The bare transport error
// ("no such host") does not tell the operator which of the two hosts in
// play — the backplane (which resolved fine, it's how we got the issuer)
// or Keycloak — is unreachable, nor how to work around it. This hint
// names the Keycloak host explicitly (distinct from the backplane-side
// auth-config discovery failure, which is worded around --issuer /
// --client-id) and points at the --resolve escape hatch. Any error that
// is not a resolution failure is returned unchanged so the existing
// device-flow classification (expired_token, access_denied, timeouts)
// still reaches the operator verbatim.
func hintKeycloakResolution(err error, issuer string) error {
	if err == nil || !auth.IsHostResolutionError(err) {
		return err
	}
	host := issuer
	if u, parseErr := url.Parse(issuer); parseErr == nil && u.Host != "" {
		host = u.Hostname()
	}
	return fmt.Errorf(
		"could not resolve the Keycloak host %q (the backplane resolved fine; this is a split-DNS gap): %w; "+
			"pass --resolve %s:443:<keycloak-ip> to pin it to a known IP for this login (mirrors `curl --resolve`)",
		host, err, host,
	)
}

// authConfig is what either the backplane discovery endpoint or the
// operator-supplied overrides resolve to. Kept as a private struct so
// the public surface stays oauth2-focused; consumers outside this
// package have no business knowing how login plumbed its discovery.
type authConfig struct {
	Issuer   string
	ClientID string
}

// resolveAuthConfig picks the auth config in priority order:
//
//  1. Overrides — both --issuer and --client-id supplied skips
//     backplane discovery entirely. This is the documented fallback
//     while G2.2's /api/v1/auth-config endpoint is still being wired
//     up, and stays useful long-term for operators behind locked-down
//     networks where the backplane isn't reachable until VPN is up
//     but the IdP is.
//  2. Partial overrides — if only one flag is supplied, we still hit
//     the backplane for the other half. Lets operators pin one half
//     (e.g. a non-standard client_id) without giving up auto-discovery
//     for the other.
//  3. Full discovery — call <backplane>/api/v1/auth-config.
//
// httpClient is injected for testability.
func resolveAuthConfig(ctx context.Context, httpClient *http.Client, backplaneURL, issuerOverride, clientIDOverride string) (authConfig, error) {
	if issuerOverride != "" && clientIDOverride != "" {
		return authConfig{Issuer: issuerOverride, ClientID: clientIDOverride}, nil
	}

	cfg, err := fetchBackplaneAuthConfig(ctx, httpClient, backplaneURL)
	if err != nil {
		// The remediation differs depending on the failure shape, but
		// the CLI can't tell a TLS verify error from a 404 reliably
		// without sniffing the wrapped error chain — and a misleading
		// hint is worse than a complete one. Both error paths name
		// the flag-override fallback AND the TLS-trust remediation so
		// the operator can pick whichever matches what they see. (The
		// TLS hint addresses internal-CA deployments where the
		// operator's system trust store doesn't yet know the
		// deployment's CA; Goal #11 RDC dogfood Signal #16, 2026-05-21.)
		if issuerOverride != "" || clientIDOverride != "" {
			// Caller pinned at least one half; surface the discovery
			// failure with a hint that pinning both flags is the
			// supported fallback.
			return authConfig{}, fmt.Errorf(
				"backplane auth-config discovery failed (%w); pass both --issuer and --client-id to skip discovery; for a private CA, pass --ca-file <pem> or install your deployment's root CA in your system trust store",
				err,
			)
		}
		return authConfig{}, fmt.Errorf(
			"backplane auth-config discovery failed (%w); rerun with --issuer and --client-id; for a private CA, pass --ca-file <pem> or install your deployment's root CA in your system trust store",
			err,
		)
	}

	if issuerOverride != "" {
		cfg.Issuer = issuerOverride
	}
	if clientIDOverride != "" {
		cfg.ClientID = clientIDOverride
	}
	return cfg, nil
}

// fetchBackplaneAuthConfig queries the backplane for its OIDC
// configuration. The endpoint shipped with v0.3.1 carried two fields
// (issuer + audience); v0.3.2 (G0.9.1-T9, after RDC dogfood Signal #16)
// added the public device-code client_id as a third field.
//
// Response shape:
//
//	{
//	  "keycloak_issuer": "...",      // realm URL — driven into Issuer
//	  "audience":        "...",      // backplane resource-server id
//	  "cli_client_id":   "..."       // public device-code client — driven into ClientID
//	}
//
// We map keycloak_issuer → Issuer and cli_client_id → ClientID. The
// audience field is intentionally NOT used here as ClientID: it is
// the confidential resource-server identifier the backplane validates
// inbound JWTs against, and Keycloak rejects device-code initiation
// against a confidential client with `401 unauthorized_client` (the
// device grant requires a public client because the CLI can't carry
// a client secret). v0.3.1 mis-mapped audience → ClientID and broke
// `meho login`'s documented happy path; the v0.3.2 endpoint adds the
// dedicated cli_client_id field for this exact reason. Older
// backplanes that don't carry the field — or operators that haven't
// wired KEYCLOAK_CLI_CLIENT_ID — surface as an empty string here,
// which we promote to an actionable error naming the public-client
// requirement rather than silently retrying with audience.
func fetchBackplaneAuthConfig(ctx context.Context, httpClient *http.Client, backplaneURL string) (authConfig, error) {
	endpoint := backplaneURL + "/api/v1/auth-config"
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, http.NoBody)
	if err != nil {
		return authConfig{}, fmt.Errorf("build auth-config request: %w", err)
	}
	req.Header.Set("Accept", "application/json")

	resp, err := httpClient.Do(req)
	if err != nil {
		return authConfig{}, fmt.Errorf("call %s: %w", endpoint, err)
	}
	defer func() { _ = resp.Body.Close() }()

	body, err := io.ReadAll(io.LimitReader(resp.Body, 64*1024))
	if err != nil {
		return authConfig{}, fmt.Errorf("read auth-config response: %w", err)
	}
	if resp.StatusCode/100 != 2 {
		excerpt := string(body)
		if len(excerpt) > 256 {
			excerpt = excerpt[:256] + "…"
		}
		return authConfig{}, fmt.Errorf("auth-config %s returned HTTP %d: %s", endpoint, resp.StatusCode, excerpt)
	}

	var payload struct {
		KeycloakIssuer string `json:"keycloak_issuer"`
		Audience       string `json:"audience"`
		CLIClientID    string `json:"cli_client_id"`
	}
	if err := decodeJSON(body, &payload); err != nil {
		return authConfig{}, fmt.Errorf("parse auth-config: %w", err)
	}
	if payload.KeycloakIssuer == "" || payload.Audience == "" {
		return authConfig{}, errors.New("auth-config response missing keycloak_issuer or audience")
	}
	if payload.CLIClientID == "" {
		// Treat absent-key and empty-string identically — both mean
		// "this backplane has not been wired with a public CLI
		// client_id". Naming the public-client requirement (and the
		// override escape hatch) up front is the highest-signal hint
		// we can give an operator who has only ever seen Keycloak's
		// `401 unauthorized_client` from the device-grant endpoint.
		return authConfig{}, fmt.Errorf(
			"auth-config response carries no cli_client_id: the backplane has not been wired with a public OAuth client for device-code login. " +
				"Ask your deployer to register a public Keycloak client (suggested name `meho-cli`, device-grant enabled, audience mapper -> backplane) " +
				"and set the chart value `config.keycloakCliClientId` (env `KEYCLOAK_CLI_CLIENT_ID`) to its client_id. " +
				"Override per-invocation with `--client-id <public-client-id>`",
		)
	}
	return authConfig{Issuer: payload.KeycloakIssuer, ClientID: payload.CLIClientID}, nil
}

// decodeJSON is a tiny wrapper that lets us swap json.Unmarshal for a
// streaming decoder later (yagni for v0.1; the response is bounded
// at 64 KiB). Kept extracted so call sites read the same way.
func decodeJSON(data []byte, into any) error {
	return json.Unmarshal(data, into)
}

// printMigrationNudge prints a one-line tip when the operator has
// memory files in the default source directory that have not yet been
// migrated. Any error (dir resolution failure, stat error) silently
// degrades to "print nothing" — the nudge must never block or fail login.
func printMigrationNudge(w io.Writer) {
	dir, err := migrate.ResolveSourceDir("")
	if err != nil {
		return
	}
	ok, err := migrate.MarkerExists(dir)
	if err != nil || ok {
		return
	}
	files, err := migrate.ScanDir(dir)
	if err != nil || len(files) == 0 {
		return
	}
	fmt.Fprintf(w, "Tip: you have %d memory file(s) at %s. Run `meho migrate memory` to sync them to MEHO.\n",
		len(files), dir)
}

// stdoutPrompter writes the device-code prompt to w. Each address and
// the user_code are on lines of their own, so a person can copy each
// cleanly. The address with the code in it (verification_uri_complete)
// comes first when the login server sends one. The short address and the
// code follow, for a person who types them on another device; RFC 8628
// §3.3.1 also asks to keep showing the code. verification_uri_complete
// is optional (§3.2): without it, only the short address and the code
// are printed.
func stdoutPrompter(w io.Writer) auth.DeviceFlowPrompter {
	return func(_ context.Context, resp *oauth2.DeviceAuthResponse) error {
		if resp.VerificationURIComplete != "" {
			fmt.Fprintf(w, "\nTo sign in, open this address. It has the code in it:\n  %s\n\nOr open the short address on any device:\n  %s\n\nAnd enter the code:\n  %s\n\n",
				resp.VerificationURIComplete, resp.VerificationURI, resp.UserCode)
		} else {
			fmt.Fprintf(w, "\nTo authenticate, open the following address:\n  %s\n\nAnd enter the code:\n  %s\n\n",
				resp.VerificationURI, resp.UserCode)
		}
		fmt.Fprint(w, "Waiting for authorisation…")
		// Tell the operator how long the code lives. Keycloak's
		// default is ten minutes; a person who knows the deadline can
		// decide whether to hurry or to rerun the login.
		if !resp.Expiry.IsZero() {
			fmt.Fprintf(w, " The code is valid for %s, until %s.",
				time.Until(resp.Expiry).Round(time.Second), resp.Expiry.Local().Format("15:04"))
		}
		fmt.Fprintln(w)
		return nil
	}
}

// humanWriter selects where operator-facing chrome — the device-code
// prompt, the success line, the migration nudge — is written. On the
// default path that is stdout. Under --print-token, stdout is reserved
// exclusively for the access token, so chrome is diverted to stderr;
// this keeps `TOKEN=$(meho login --print-token <url>)` free of any
// bytes but the credential. Extracted to package scope so the routing
// decision is unit-testable in isolation, matching the discipline
// status.go applies to its own token-redaction helper.
func humanWriter(stdout, stderr io.Writer, printToken bool) io.Writer {
	if printToken {
		return stderr
	}
	return stdout
}

// printAccessToken writes tok to w followed by exactly one newline and
// nothing else. It is the only function that writes to stdout on the
// `meho login --print-token` path, so the stdout contract lives here:
// piped output is `wc -l == 1` and a `$(...)` capture yields exactly
// the token. Mirrors status.go's redactJWTLike — exposed at package
// scope so a unit test can pin the exact stdout shape.
func printAccessToken(w io.Writer, tok string) {
	fmt.Fprintln(w, tok)
}

// saveLoginConfig stores the backplane URL in the config file, so
// later commands can find it without the person typing it again. The
// token is already stored at this point, so a failure is a warning, not
// an error: the next command can name the backplane with --backplane.
// That holds also when the lock of the file is not free in time.
//
// Only a missing file counts as an empty config. On any other read
// error the file stays as it is, so the settings in it are kept.
//
// The line about a changed backplane comes from the config read under
// the lock, and it is printed only after the write worked. So a second
// login at the same time cannot make it wrong.
func saveLoginConfig(humanOut, errOut io.Writer, backplaneURL, caFile string) {
	var line string
	err := auth.UpdateConfig(func(prev auth.Config, loadErr error) (auth.Config, error) {
		if loadErr != nil && !errors.Is(loadErr, auth.ErrConfigNotFound) {
			return auth.Config{}, loadErr
		}
		line = backplaneChangeLine(prev, backplaneURL)
		return configAfterLogin(prev, backplaneURL, caFile), nil
	})
	if err != nil {
		fmt.Fprintf(errOut, "warning: failed to persist backplane URL to config file: %v\n", err)
		return
	}
	if line != "" {
		fmt.Fprintln(humanOut, line)
	}
}

// backplaneChangeLine is the line a login prints when it replaces the
// saved backplane URL prev.BackplaneURL with another one, or "". All
// profiles share that URL, so a login for one profile changes it for
// every profile, and the tenant chosen for the old backplane is dropped.
func backplaneChangeLine(prev auth.Config, backplaneURL string) string {
	if prev.BackplaneURL == "" || sameBackplane(prev.BackplaneURL, backplaneURL) {
		return ""
	}
	line := fmt.Sprintf("The saved backplane URL changes from %s to %s, for all profiles.", prev.BackplaneURL, backplaneURL)
	if prev.Tenant != nil {
		line += " The chosen tenant is cleared."
	}
	return line
}

// configAfterLogin is the config `meho login` writes: the backplane
// URL, plus what the person chose earlier for the same backplane. A new
// login keeps the tenant chosen with `meho tenants use`, because the
// token still lists all of the person's tenants (#5241), and keeps the
// CA file unless caFile names a new one. prev is the config on disk; a
// zero Config when there is no config file yet.
func configAfterLogin(prev auth.Config, backplaneURL, caFile string) auth.Config {
	cfg := auth.Config{BackplaneURL: backplaneURL, CAFile: caFile}
	if !sameBackplane(prev.BackplaneURL, backplaneURL) {
		return cfg
	}
	cfg.Tenant = prev.Tenant
	if cfg.CAFile == "" {
		cfg.CAFile = prev.CAFile
	}
	return cfg
}
