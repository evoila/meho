// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Behavioural suite for bin/meho-mcp-remote — the Claude Code plugin's
// stdio shim wrapper. The wrapper no longer floats mcp-remote's transitive
// tree via `npx -y`; it vendors the exact tree from the committed
// package-lock.json with `npm ci --omit=dev` into a per-operator cache, then
// runs the lock-installed local mcp-remote entry in place (#309). Two
// contracts are pinned here:
//   1. The install path — the shim runs `npm ci` from the committed lock and
//      never falls back to `npx -y`; a warm cache is not re-installed.
//   2. The child argv — the URL and the static-OAuth scope metadata handed to
//      the vendored entry are exactly what the previous npx invocation passed.
//      The shim runs the entry through lib/login-guard.mjs (#3961), which
//      keeps that argv; the guard's own rules are pinned in
//      login-guard.test.mjs.
//
// No network / no real npm: `npm` and `npx` are stubbed on a controlled PATH.
// The `npm` stub fabricates a minimal mcp-remote tree (package.json `bin` +
// an entry that echoes its argv one-per-line) so the shim can resolve and
// `exec` a real local entry — the same resolution the real vendored tree
// uses — without touching the registry. The `npx` stub fails loudly, so any
// regression back to `npx -y` turns the suite red.

import { spawnSync } from "node:child_process";
import {
  chmodSync,
  existsSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { after, test } from "node:test";
import assert from "node:assert/strict";

const HERE = dirname(fileURLToPath(import.meta.url));
const PLUGIN_ROOT = join(HERE, "..");
const WRAPPER = join(PLUGIN_ROOT, "bin", "meho-mcp-remote");
const URL = "https://meho.internal.example/mcp";
const DEFAULT_SCOPE = "mcp:read mcp:execute offline_access";

// Real `node` must stay resolvable under the controlled PATH: the shim shells
// out to `node` to resolve the vendored entry, then `exec node <entry> …`.
const NODE_DIR = dirname(process.execPath);

// A temp bin dir holding stub `npm` and `npx`. The npm stub fabricates a
// mcp-remote tree on `npm ci` and appends its argv+cwd to $NPM_LOG. The npx
// stub records any invocation to $NPX_LOG and exits non-zero — the shim must
// never reach it.
const STUB_BIN = mkdtempSync(join(tmpdir(), "meho-plugin-stub-"));
writeFileSync(
  join(STUB_BIN, "npm"),
  [
    "#!/usr/bin/env bash",
    'printf "%s (cwd=%s)\\n" "$*" "$PWD" >> "$NPM_LOG"',
    'if [ "$1" = "ci" ]; then',
    "  mkdir -p node_modules/mcp-remote/dist",
    "  cat > node_modules/mcp-remote/package.json <<'PKG'",
    '{ "name": "mcp-remote", "version": "0.1.39", "bin": { "mcp-remote": "dist/proxy.js" } }',
    "PKG",
    "  cat > node_modules/mcp-remote/dist/proxy.js <<'PROXY'",
    "#!/usr/bin/env node",
    "// STUB_HANG: act like mcp-remote waiting for a browser login.",
    "if (process.env.STUB_HANG) setInterval(() => {}, 1000);",
    "else for (const a of process.argv.slice(2)) console.log(a);",
    "PROXY",
    "  chmod +x node_modules/mcp-remote/dist/proxy.js",
    "fi",
    "exit 0",
    "",
  ].join("\n"),
);
chmodSync(join(STUB_BIN, "npm"), 0o755);
writeFileSync(
  join(STUB_BIN, "npx"),
  [
    "#!/usr/bin/env bash",
    'printf "npx %s\\n" "$*" >> "$NPX_LOG"',
    'echo "meho-plugin-test: npx must not be invoked by the shim" >&2',
    "exit 1",
    "",
  ].join("\n"),
);
chmodSync(join(STUB_BIN, "npx"), 0o755);
const PATH_WITH_STUB = `${STUB_BIN}:${NODE_DIR}:/usr/bin:/bin`;

// The shim asks MEHO for the login client of Claude Code
// (GET /api/v1/auth-config, lib/tool-client.mjs). No network in this suite:
// a preload replaces fetch in every node process the shim starts. It answers
// STUB_AUTH_CONFIG (a JSON body) and writes each requested URL to
// STUB_FETCH_LOG. Without STUB_AUTH_CONFIG it answers {} like an older MEHO;
// with STUB_FETCH_FAIL it fails like an unreachable MEHO.
const FETCH_STUB = join(STUB_BIN, "fetch-stub.mjs");
writeFileSync(
  FETCH_STUB,
  [
    'import { appendFileSync } from "node:fs";',
    "globalThis.fetch = async (url) => {",
    "  if (process.env.STUB_FETCH_LOG) appendFileSync(process.env.STUB_FETCH_LOG, `${url}\\n`);",
    '  if (process.env.STUB_FETCH_FAIL) throw new TypeError("fetch failed");',
    '  const status = Number(process.env.STUB_AUTH_STATUS ?? "200");',
    '  return new Response(process.env.STUB_AUTH_CONFIG ?? "{}", {',
    "    status,",
    '    headers: { "content-type": "application/json" },',
    "  });",
    "};",
    "",
  ].join("\n"),
);
const NODE_OPTIONS = `--import=${pathToFileURL(FETCH_STUB).href}`;

const TMP_DIRS = [STUB_BIN];
after(() => {
  for (const d of TMP_DIRS) rmSync(d, { recursive: true, force: true });
});

function freshCache() {
  const dir = mkdtempSync(join(tmpdir(), "meho-plugin-cache-"));
  TMP_DIRS.push(dir);
  return dir;
}

// Run the wrapper with the stubs on PATH, a private vendor cache, and no
// operator config file (MEHO_PLUGIN_CONFIG points at a nonexistent path, so
// the wrapper's optional `. "$config_file"` sourcing is skipped). Each run
// gets its own npm/npx log files.
function runWrapper({ cache = freshCache(), extraEnv = {} } = {}) {
  const npmLog = join(cache, "npm-invocations.log");
  const npxLog = join(cache, "npx-invocations.log");
  const res = spawnSync(WRAPPER, [], {
    encoding: "utf8",
    timeout: 20000,
    env: {
      PATH: PATH_WITH_STUB,
      MEHO_MCP_URL: URL,
      MEHO_PLUGIN_CACHE: cache,
      MEHO_PLUGIN_CONFIG: join(cache, "does-not-exist.env"),
      NPM_LOG: npmLog,
      NPX_LOG: npxLog,
      NODE_OPTIONS,
      ...extraEnv,
    },
  });
  return { res, cache, npmLog, npxLog };
}

// Parse the fabricated entry's line-per-arg stdout. The vendored entry is
// exec'd as `node <entry> <url> --static-oauth-client-info {…}
// --static-oauth-client-metadata {…}`, so it echoes argv.slice(2): the URL
// followed by the two static-OAuth flag/value pairs.
function argvFrom(stdout) {
  return stdout.split("\n").filter((l) => l.length > 0);
}
function scopeMetadataFrom(stdout) {
  const args = argvFrom(stdout);
  const i = args.indexOf("--static-oauth-client-metadata");
  assert.notEqual(i, -1, `metadata flag absent in argv: ${stdout}`);
  return JSON.parse(args[i + 1]);
}

test("vendors from the committed lock and runs the local entry, not npx", () => {
  const { res, npmLog, npxLog } = runWrapper();
  assert.equal(res.status, 0, `wrapper exited non-zero: ${res.stderr}`);
  const args = argvFrom(res.stdout);
  // New shape: the local entry receives the URL first (no `-y mcp-remote@…`
  // npx preamble), then the static-OAuth flags.
  assert.equal(args[0], URL);
  assert.equal(args[1], "--static-oauth-client-info");
  assert.deepEqual(scopeMetadataFrom(res.stdout), { scope: DEFAULT_SCOPE });
  // npm ci ran from the committed lock; npx was never reached.
  assert.match(readFileSync(npmLog, "utf8"), /^ci --omit=dev/m);
  assert.equal(existsSync(npxLog), false, "npx stub must not have run");
});

test("client id + url are handed to the vendored entry verbatim", () => {
  const { res } = runWrapper();
  const args = argvFrom(res.stdout);
  const i = args.indexOf("--static-oauth-client-info");
  assert.notEqual(i, -1, `client-info flag absent: ${res.stdout}`);
  assert.deepEqual(JSON.parse(args[i + 1]), { client_id: "meho-mcp" });
});

test("the shim runs mcp-remote through the login guard", () => {
  // The stub never connects; the guard must stop it after the time limit.
  const { res } = runWrapper({
    extraEnv: { STUB_HANG: "1", MEHO_MCP_LOGIN_TIMEOUT: "1" },
  });
  assert.equal(res.status, 1, `expected the guard to stop the stub: ${res.stderr}`);
  assert.match(res.stderr, /did not connect within 1 second/);
});

test("MEHO_MCP_LOGIN_TIMEOUT set in the config file reaches the guard", () => {
  // plugin.env is sourced, not exported; the shim must export this value
  // for the guard, which runs as a separate node process.
  const cache = freshCache();
  const config = join(cache, "plugin.env");
  writeFileSync(config, "MEHO_MCP_LOGIN_TIMEOUT=1\n");
  const { res } = runWrapper({
    cache,
    extraEnv: { STUB_HANG: "1", MEHO_PLUGIN_CONFIG: config },
  });
  assert.equal(res.status, 1, `expected the guard to stop the stub: ${res.stderr}`);
  assert.match(res.stderr, /did not connect within 1 second/);
});

test("a warm cache is not re-installed on the next launch", () => {
  const cache = freshCache();
  const first = runWrapper({ cache });
  assert.equal(first.res.status, 0, first.res.stderr);
  const second = runWrapper({ cache });
  assert.equal(second.res.status, 0, second.res.stderr);
  // Both launches share one npm log (keyed on the cache dir). Only the first
  // should have triggered `npm ci`; the second sees the matching lock + tree.
  const ciRuns = readFileSync(first.npmLog, "utf8")
    .split("\n")
    .filter((l) => l.startsWith("ci "));
  assert.equal(ciRuns.length, 1, `expected exactly one npm ci, got:\n${ciRuns.join("\n")}`);
});

// offline_access makes Keycloak issue an offline refresh token, so the login
// lasts until the client's offline idle limit (48 h recommended) instead of
// ending at the realm's SSO idle limit (30 min by default).
test("default scope asks for offline_access so the login lasts", () => {
  const { res } = runWrapper();
  assert.equal(res.status, 0, res.stderr);
  const scopes = scopeMetadataFrom(res.stdout).scope.split(" ");
  assert.ok(scopes.includes("offline_access"), `offline_access missing: ${scopes}`);
});

test("override: MEHO_MCP_SCOPES sets the requested scope verbatim", () => {
  const elevated = "mcp:read mcp:execute mcp:admin";
  const { res } = runWrapper({ extraEnv: { MEHO_MCP_SCOPES: elevated } });
  assert.equal(res.status, 0, res.stderr);
  assert.deepEqual(scopeMetadataFrom(res.stdout), { scope: elevated });
});

test("empty MEHO_MCP_SCOPES falls back to the default surface", () => {
  const { res } = runWrapper({ extraEnv: { MEHO_MCP_SCOPES: "" } });
  assert.equal(res.status, 0, res.stderr);
  assert.deepEqual(scopeMetadataFrom(res.stdout), { scope: DEFAULT_SCOPE });
});

test("whitespace-only MEHO_MCP_SCOPES falls back to the default surface", () => {
  const { res } = runWrapper({ extraEnv: { MEHO_MCP_SCOPES: "   " } });
  assert.equal(res.status, 0, res.stderr);
  assert.deepEqual(scopeMetadataFrom(res.stdout), { scope: DEFAULT_SCOPE });
});

// The current tenant (#5242): MEHO_TENANT becomes the Meho-Tenant header that
// MEHO reads (backend auth/current_tenant.py TENANT_HEADER). Without it, no
// header, so a person with one tenant sees no change.
function headersFrom(stdout) {
  const args = argvFrom(stdout);
  return args.flatMap((a, i) => (a === "--header" ? [args[i + 1]] : []));
}

test("MEHO_TENANT is sent as the Meho-Tenant header", () => {
  const { res } = runWrapper({ extraEnv: { MEHO_TENANT: "tenant-b" } });
  assert.equal(res.status, 0, res.stderr);
  assert.deepEqual(headersFrom(res.stdout), ["Meho-Tenant: tenant-b"]);
  // The header comes after the static-OAuth flags; the URL stays first.
  assert.equal(argvFrom(res.stdout)[0], URL);
});

test("MEHO_TENANT set in the config file is sent, with spaces trimmed", () => {
  const cache = freshCache();
  const config = join(cache, "plugin.env");
  writeFileSync(config, 'MEHO_TENANT="  tenant b  "\n');
  const { res } = runWrapper({ cache, extraEnv: { MEHO_PLUGIN_CONFIG: config } });
  assert.equal(res.status, 0, res.stderr);
  assert.deepEqual(headersFrom(res.stdout), ["Meho-Tenant: tenant b"]);
});

test("no MEHO_TENANT, or an empty one, sends no header", () => {
  for (const extraEnv of [{}, { MEHO_TENANT: "" }, { MEHO_TENANT: "   " }]) {
    const { res } = runWrapper({ extraEnv });
    assert.equal(res.status, 0, res.stderr);
    assert.deepEqual(headersFrom(res.stdout), [], JSON.stringify(extraEnv));
    assert.equal(argvFrom(res.stdout).length, 5);
  }
});

// The login client of Claude Code (#6210). With MCP_CLIENT_PER_TOOL_KIND on,
// MEHO lists one client per tool kind; the shim then signs in with the
// claude-code client and sends "Meho-Tool: claude-code", so Claude Code keeps
// a saved login of its own.
const TOOL_LIST = JSON.stringify({
  cli_client_id: "meho-cli",
  mcp_clients: { "claude-code": "meho-mcp-code", "claude-desktop": "meho-mcp-desktop" },
});

function clientIdFrom(stdout) {
  const args = argvFrom(stdout);
  const i = args.indexOf("--static-oauth-client-info");
  assert.notEqual(i, -1, `client-info flag absent: ${stdout}`);
  return JSON.parse(args[i + 1]).client_id;
}

test("MEHO lists a client for Claude Code: the shim uses it and sends Meho-Tool", () => {
  const cache = freshCache();
  const fetchLog = join(cache, "fetch.log");
  const { res } = runWrapper({
    cache,
    extraEnv: { STUB_AUTH_CONFIG: TOOL_LIST, STUB_FETCH_LOG: fetchLog },
  });
  assert.equal(res.status, 0, res.stderr);
  assert.equal(clientIdFrom(res.stdout), "meho-mcp-code");
  assert.deepEqual(headersFrom(res.stdout), ["Meho-Tool: claude-code"]);
  assert.equal(argvFrom(res.stdout)[0], URL);
  // The list comes from the auth-config route next to /mcp.
  assert.deepEqual(readFileSync(fetchLog, "utf8").trim().split("\n"), [
    "https://meho.internal.example/api/v1/auth-config",
  ]);
});

test("MEHO lists no client for Claude Code: meho-mcp and no Meho-Tool header", () => {
  for (const body of [
    { cli_client_id: "meho-cli" }, // an older MEHO
    { mcp_clients: {}, mcp_clients_status: "ok" },
    { mcp_clients: { "claude-desktop": "meho-mcp-desktop" }, mcp_clients_status: "ok" },
  ]) {
    const { res } = runWrapper({ extraEnv: { STUB_AUTH_CONFIG: JSON.stringify(body) } });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(clientIdFrom(res.stdout), "meho-mcp", JSON.stringify(body));
    assert.deepEqual(headersFrom(res.stdout), [], JSON.stringify(body));
  }
});

test("MEHO auth-config lookup failures stop the shim instead of falling back to meho-mcp", () => {
  for (const extraEnv of [
    { STUB_FETCH_FAIL: "1" },
    { STUB_AUTH_STATUS: "503", STUB_AUTH_CONFIG: TOOL_LIST },
    { STUB_AUTH_CONFIG: "not json" },
    { STUB_AUTH_CONFIG: JSON.stringify({ mcp_clients: null, mcp_clients_status: "unknown" }) },
    { STUB_AUTH_CONFIG: JSON.stringify({ mcp_clients: null, mcp_clients_status: "ok" }) },
    { STUB_AUTH_CONFIG: JSON.stringify({ mcp_clients: ["meho-mcp-code"] }) },
    { STUB_AUTH_CONFIG: JSON.stringify({ mcp_clients: { "claude-code": "" } }) },
    { STUB_AUTH_CONFIG: JSON.stringify({ mcp_clients: { "claude-code": 'bad" name' } }) },
  ]) {
    const { res } = runWrapper({ extraEnv });
    assert.equal(res.status, 1, JSON.stringify(extraEnv));
    assert.equal(res.stdout, "", JSON.stringify(extraEnv));
    assert.match(res.stderr, /cannot pick a login client/, JSON.stringify(extraEnv));
  }
});

test("MEHO_MCP_CLIENT_ID wins over the list, and MEHO is not asked", () => {
  const cache = freshCache();
  const fetchLog = join(cache, "fetch.log");
  const { res } = runWrapper({
    cache,
    extraEnv: {
      STUB_AUTH_CONFIG: TOOL_LIST,
      STUB_FETCH_LOG: fetchLog,
      MEHO_MCP_CLIENT_ID: "my-mcp",
    },
  });
  assert.equal(res.status, 0, res.stderr);
  assert.equal(clientIdFrom(res.stdout), "my-mcp");
  assert.deepEqual(headersFrom(res.stdout), []);
  assert.equal(existsSync(fetchLog), false, "MEHO must not be asked");
});

test("MEHO_MCP_CLIENT_ID set in the config file wins too", () => {
  const cache = freshCache();
  const config = join(cache, "plugin.env");
  writeFileSync(config, "MEHO_MCP_CLIENT_ID=my-mcp\n");
  const { res } = runWrapper({
    cache,
    extraEnv: { STUB_AUTH_CONFIG: TOOL_LIST, MEHO_PLUGIN_CONFIG: config },
  });
  assert.equal(res.status, 0, res.stderr);
  assert.equal(clientIdFrom(res.stdout), "my-mcp");
  assert.deepEqual(headersFrom(res.stdout), []);
});

test("the tenant header and the tool header are both sent", () => {
  const { res } = runWrapper({
    extraEnv: { STUB_AUTH_CONFIG: TOOL_LIST, MEHO_TENANT: "tenant-b" },
  });
  assert.equal(res.status, 0, res.stderr);
  assert.deepEqual(headersFrom(res.stdout), ["Meho-Tenant: tenant-b", "Meho-Tool: claude-code"]);
});

// The committed lock is the security artifact: it must pin mcp-remote to the
// smoke-tested build and integrity-lock the transitive tree — including the
// hardened `qs` the desktop bundle already pins (#3444) — so a floating
// transitive version cannot slip in without a reviewed lockfile change.
test("committed package-lock pins mcp-remote + integrity-locks the tree", () => {
  assert.ok(
    existsSync(join(PLUGIN_ROOT, "package.json")),
    "package.json must be committed",
  );
  const lock = JSON.parse(
    readFileSync(join(PLUGIN_ROOT, "package-lock.json"), "utf8"),
  );
  // 0.1.39 answers a call that needs a new login with an error instead of
  // never answering it; lib/login-guard.mjs relies on that (#3961).
  assert.equal(lock.packages[""].dependencies["mcp-remote"], "0.1.39");
  assert.equal(lock.packages["node_modules/mcp-remote"].version, "0.1.39");
  assert.equal(lock.packages["node_modules/qs"].version, "6.17.0");
  const integrities = Object.values(lock.packages).filter((p) => p.integrity);
  assert.ok(integrities.length >= 1, "transitive tree must carry integrity hashes");
});
