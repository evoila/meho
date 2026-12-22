<!--
SPDX-License-Identifier: Apache-2.0
Copyright (c) 2026 evoila Group
-->

# Vault provisioning — consumer-side requirements

> Producer-side spec for what an operator's Vault deployment must
> provide before the MEHO backplane can run its federation chain
> against it. The actual provisioning lives on the consumer side
> (in the operator's own runbook); this doc is the contract the consumer reads
> to know what to build, and the verification commands either side
> can run to prove the handshake works.

## Built-in OpenBao or your own Vault

With the built-in OpenBao (`coreVault.enabled: true`, the chart default
since 0.45.0), the chart's setup Job does surfaces 1–6 for you, and the
chart points the backplane at them. What the Job makes is listed in
[`docs/codebase/core-vault-init.md`](../codebase/core-vault-init.md).
Differences from the recipe below:

- The `meho-mcp` role also copies `tenant_id` and `tenant_role` from the
  token into the login. Three groups, one per `tenant_role`, give the
  tenant policies of
  [`connector-vault-tenant-policy.md`](./connector-vault-tenant-policy.md),
  so each tenant reads and writes only `secret/tenants/<tenant id>/`.
- The scheduler token is in the Secret `<release>-core-vault-scheduler`;
  the backplane reads it as a file (`VAULT_SCHEDULER_TOKEN_FILE`).
- Surface 7 does not apply yet: the check runner cannot log in to the
  built-in OpenBao.
- Surface 8 (an extra role for a teardown target) is still a manual step
  for a Vault admin, on the `jwt` mount.

The rest of this page is the recipe for a Vault you bring yourself
(`coreVault.enabled: false`).

## Why this lives in `evoila/meho`

The federation chain is wired in `backend/src/meho_backplane/auth/vault.py`
and exercised on every authenticated request to `/api/v1/health`.
When the chassis changes the shape of "what Vault must accept" — a
new audience, a new mount path, a new KV layout — this document
changes in lock-step with the code; the consumer's provisioning
runbook doesn't need to know about chassis-side renames as long as
the contract on this page holds.

## What the backplane needs

Six distinct Vault surfaces. The first four ship via Goal #11's
cross-repo deps. The fifth — the federation-proof test KV
path — is the surface most easily missed during provisioning. The
sixth — the **scheduler service token** — is a *separate* static-token
identity (not the JWT-login role) that the scheduler uses to read and
**write** agent `client_credentials` secrets; its write capability is
the one most easily under-provisioned (see surface 6).

### 1. JWT auth method — on a **dedicated mount**

The backplane authenticates with Vault's **JWT auth method**
(`auth.jwt.jwt_login` → `POST /auth/<mount>/login`; see
[`backend/src/meho_backplane/auth/vault.py`](../../backend/src/meho_backplane/auth/vault.py)),
forwarding the operator/service JWT for JWKS validation. It does
**not** use the interactive `vault login -method=oidc` flow. Mount the
JWT method at a **dedicated path** — `auth/jwt` matches the
backplane's default `VAULT_OIDC_MOUNT_PATH` (`jwt`):

```bash
vault auth enable -path=jwt jwt
vault write auth/jwt/config \
  oidc_discovery_url=https://<keycloak-host>/realms/<realm> \
  oidc_discovery_ca_pem=@<ca.pem> \
  default_role=meho-mcp
```

`oidc_discovery_ca_pem` is only needed when Keycloak presents an
internal-CA cert. Any mount path works — set `VAULT_OIDC_MOUNT_PATH`
to match (e.g. `-path=jwt-meho` ↔ `VAULT_OIDC_MOUNT_PATH=jwt-meho`).
The discovery URL must match `KEYCLOAK_ISSUER_URL` in the backplane's
ConfigMap exactly. Trailing slashes are normalised on the producer
side.

> **Do not put this on an `auth/oidc/` mount.** Once a mount is in
> OIDC-login mode (`oidc_discovery_url` + `oidc_client_id` set), Vault
> (confirmed on 1.21.2) rejects a `role_type=jwt` role on that same
> mount — login fails with `error configuring token validator:
> unsupported config type`, and setting both `oidc_discovery_url` and
> `jwks_url` on one config is rejected too. It also collides with
> operators who want the interactive `vault login -method=oidc` path
> on `auth/oidc/`: a single mount cannot serve both an OIDC-login role
> and the backplane's `role_type=jwt` role. A dedicated `jwt`-type
> mount serves `role_type=jwt` with `oidc_discovery_url` for JWKS with
> no conflict. (evoila/meho#553.)

### 2. Role `meho-mcp`

Bound to the Keycloak realm, to the backplane's audience and to the
addresses MEHO uses, on the dedicated `jwt` mount from surface 1. Default
role name `meho-mcp` per
[`backend/src/meho_backplane/settings.py`](../../backend/src/meho_backplane/settings.py)'s
`VAULT_OIDC_ROLE`; configurable via env var if a different name fits
the operator's Vault conventions.

```bash
vault write auth/jwt/role/meho-mcp \
  role_type=jwt \
  user_claim=sub \
  bound_audiences=<keycloak-audience> \
  token_bound_cidrs=<meho-address-1>,<meho-address-2> \
  policies=meho-mcp \
  token_ttl=5m
```

The `bound_audiences` value must match `KEYCLOAK_AUDIENCE` in the
backplane's ConfigMap. (Substitute `jwt` with your chosen mount path
if you didn't use the default.)

`token_bound_cidrs` lists the addresses MEHO's pods use to reach your
Vault. Bind the role to them: only MEHO needs to reach the Vault login
path, and the token Vault issues works only from those addresses.
Bind an address range (CIDR) that covers every address MEHO can use: the
pod network range when Vault sees pod addresses. Do not bind a single pod
address. A pod gets a new address at each restart and rollout, and then
every Vault login of MEHO fails.
`token_ttl=5m` is enough, because MEHO revokes its Vault token after each
use.

The binding uses the address Vault sees on the connection. When MEHO
reaches Vault through a proxy, a load balancer or node address
translation, Vault may see another address. Then bind the addresses
Vault sees: every node address, or the outbound address of the
translation. Check the address in the Vault audit log (`remote_address`)
after a first login.

### 3. Policy `meho-mcp`

One recipe: the per-tenant policy. Each tenant reads only
`secret/tenants/<tenant_id>/`, which is MEHO's default target layout.
The three per-tenant policies (read-only, operator, admin) and the
identity wiring that makes them resolve are in
[`connector-vault-tenant-policy.md`](./connector-vault-tenant-policy.md)
§2 to §4. Bind them to the role's logins through identity groups, and
give each tenant's callers the group that matches their `tenant_role`.

The per-tenant policy grants only the tenant folders. A target whose
`secret_ref`, or for VCF Automation whose `extras.provider_secret_ref`,
points somewhere else (for example under `secret/meho/`) needs its secret
moved. Keep the old policy and its grants until the move
is done, and do the steps in this order:

1. Set up the login of every person and every agent that uses MEHO (the
   entity metadata and the group below).
2. Bind the per-tenant policies through the groups next to the old
   policy, so each login reads both the old paths and its tenant folder.
   If Sensors check targets, add the new paths to the check runner's
   policy too (surface 7), and keep its old paths.
3. Copy each distinct secret once into `secret/tenants/<tenant_id>/`.
   Targets of one tenant that shared a secret point to the same new
   path. Update the target's `secret_ref` or `provider_secret_ref`.
   `meho targets list --json` does not show `extras`: read
   `provider_secret_ref` of each VCF Automation target with
   `meho targets describe <name> --json`. It is optional, so a target
   without it has nothing to move. For `provider_secret_ref`, keep every
   other key of `extras` with its value and type.
   `meho targets update --extra` replaces the whole map and writes every
   value as text. When `extras` holds a value that is not text (a
   boolean, a number, a list or an object), take `extras` from the raw
   answer of `GET /api/v1/targets/<name>` and save it. Do not take it
   from `meho targets describe`: the CLI reads numbers as decimals and
   can round a large whole number. Change only `provider_secret_ref`
   with a JSON tool that keeps whole numbers exact (for example the
   `json` module of Python), and send the full object in one
   `PATCH /api/v1/targets/<name>` with the body `{"extras": {...}}`.
   A change made with a person's token only asks for approval: the
   PATCH answers `202` and `meho targets update` exits 0. Wait until a
   person approves each request (or make the change in the web console,
   where it applies at once). Then check that the target shows the new
   path. After a PATCH, read `GET /api/v1/targets/<name>` again and
   compare its `extras` with the saved answer, with the same exact JSON
   tool. Go to step 4 only after this check, because the old grants
   still let the old path work.
4. Check that MEHO reads the moved secret through the target: run a
   read-only operation on the target, and for a moved provider secret
   also a read-only operation of the provider plane. A direct Vault read
   of the new path does not prove that the target points to it, and
   `meho targets probe` alone does not prove it either, because some
   connectors probe without a login. For a target that a
   Sensor checks, also check that its next scheduled run shows a real
   state, not `unknown`.
5. Only then remove the old grants. Without the setup of step 1, each
   read of that person or agent fails after the old grants are gone,
   while the health check still passes.

The steps are in
[`vault-per-tenant-migration.md`](./vault-per-tenant-migration.md).

Set the tenant metadata and the group on the entity that the JWT login
really uses. Vault finds that entity by its alias: the alias name is the
caller's `sub` claim (`user_claim=sub`), on the accessor of the `jwt`
mount. An entity whose `name` is the same `sub` is not linked by the name
alone. So for each caller:

```bash
# The accessor of the jwt mount (use your mount path if it is not jwt/).
ACCESSOR=$(vault auth list -format=json | jq -r '."jwt/".accessor')

# a) The caller has not logged in yet: create the entity and link the
#    login to it with an alias.
ENTITY_ID=$(vault write -format=json identity/entity \
  name="<operator-sub>" metadata=tenant_id="<tenant-uuid>" | jq -r .data.id)
vault write identity/entity-alias \
  name="<operator-sub>" canonical_id="$ENTITY_ID" mount_accessor="$ACCESSOR"

# b) The caller has logged in once: Vault already made an entity and an
#    alias for the login. Find that entity and set the metadata on it.
ENTITY_ID=$(vault write -format=json identity/lookup/entity \
  alias_name="<operator-sub>" alias_mount_accessor="$ACCESSOR" | jq -r .data.id)
vault write identity/entity/id/"$ENTITY_ID" metadata=tenant_id="<tenant-uuid>"

# Then put this entity id into the tenant's role group
# (connector-vault-tenant-policy.md §4, member_entity_ids).
```

**One tenant for each login identity.** The entity holds one `tenant_id`
value. A person who works in more than one tenant (`meho tenants use`)
keeps the same `sub`, so the same entity. Setting `tenant_id` again
replaces the first value, and then that person cannot read the first
tenant's secrets. So this recipe needs a separate login identity (its own
`sub`) for each tenant a person works in. If one login is used in more
than one tenant, check the read in each tenant (steps 2 and 3 of
[`connector-vault-tenant-policy.md`](./connector-vault-tenant-policy.md)
§5) before you remove the old grants.

Check the result with the caller's own login, not with a root token. Log
in as [`connector-vault-tenant-policy.md`](./connector-vault-tenant-policy.md)
§5 says, from one of the addresses in `token_bound_cidrs`. Then check that
the login uses this entity:

```bash
vault token lookup -format=json | jq -r .data.entity_id   # Expect: $ENTITY_ID
```

Steps 2 and 3 of that §5 check the read of the tenant's own secret and the
refused read of another tenant's secret.

The policy `meho-mcp` on the role itself grants only the health test
secret (surface 5):

```hcl
path "secret/data/meho/test/federation" {
  capabilities = ["read"]
}
path "secret/metadata/meho/test/federation" {
  capabilities = ["read"]
}
```

Both paths are required: KV v2 splits the secret value (`/data/`)
from its metadata (`/metadata/`); the backplane reads `/data/`
through hvac's `secrets.kv.v2.read_secret_version`, and the read
also touches `/metadata/` to honour `raise_on_deleted_version`.

### 4. KV v2 mount at `secret/`

The default Vault convention. Configurable via `vault.paths.kv` in
the chart (default `secret/meho`); the backplane reads under that
prefix.

```bash
vault secrets enable -path=secret -version=2 kv  # if not already
```

Existing labs that already have `secret/` mounted as KV v2 (the
default in fresh Vault installs) don't need to do this; the policy
above will Just Work.

### 5. Federation-proof test KV path `secret/meho/test/federation`

**This is the surface most easily missed.** The producer-side
`/api/v1/health` handler reads `secret/meho/test/federation` on
every authenticated call to prove the federation chain works
end-to-end (Keycloak JWT → Vault OIDC login → KV read). The
producer-side path is hard-coded as `_FEDERATION_PROOF_PATH` in
[`backend/src/meho_backplane/api/v1/health.py`](../../backend/src/meho_backplane/api/v1/health.py)
and intentionally not configurable in v0.1 — per-route customisation
of which secret to read lands with the first connector post-Goal-2.

The data at this exact path **must exist** when smoke leg #4
("Vault federation works") is run, otherwise the read fails with
`vault.read_ok=false` + `detail="read_failed: InvalidPath"` and the
smoke verifier exits 1 even though the entire rest of the
federation chain (auth, login, role binding, policy) is healthy.
The diagnostic is misleading because the failure looks like a chain
break when it's actually a missing fixture.

Provisioning command (one-time, value content immaterial):

```bash
vault kv put secret/meho/test/federation \
  purpose="MEHO v0.1 federation-proof fixture" \
  note="Read by /api/v1/health; absence breaks smoke.sh leg #4"
```

The value's *content* is never read by the backplane — only the
presence of the path is asserted (via hvac's KV v2 metadata
read returning a non-error response with a `version` field). Any
non-empty key set works; the two keys above are a self-documenting
default the lab admin can grep for during incident response.

### 6. Scheduler service token — read **and write** on agent credentials

The scheduler is operator-less (no Keycloak JWT to forward to Vault's
JWT auth method), so it authenticates with a **static service token**
passed via `VAULT_SCHEDULER_TOKEN`
([`backend/src/meho_backplane/settings.py`](../../backend/src/meho_backplane/settings.py)).
This is a *distinct* identity from the `meho-mcp` JWT-login role
(surfaces 1–3): it is bound to its own narrow policy on the
agent-credentials KV path
(`scheduler_agent_vault_path_pattern`, default
`secret/data/agents/{tenant_id}_{client_id}/credentials`, which the
policy below covers with `secret/data/agents/+/credentials`).

The capability scope must be **read + write**, not read-only:

- **Read** — the scheduler resolves an agent's `client_credentials`
  secret Vault-first before firing a scheduled invocation
  ([`read_agent_secret`](../../backend/src/meho_backplane/scheduler/vault_credentials.py)).
- **Write** (`create` + `update`) — agent-principal **registration**
  mints the Keycloak-generated client secret into Vault under the same
  token
  ([`write_agent_secret`](../../backend/src/meho_backplane/scheduler/vault_credentials.py),
  called from
  [`AgentPrincipalService.register`](../../backend/src/meho_backplane/auth/agent_principals.py)).
  A read-only token makes Vault answer the write with a 403, which the
  backplane surfaces as a `502 scheduler_vault_write_error` (REST/UI) or
  a JSON-RPC `-32602` "scheduler Vault write failed" (MCP
  `meho_agent_principals_register`); registration then rolls back the
  just-created Keycloak client so no unschedulable agent is left behind.

A **dead token** — revoked, expired, or one whose periodic lease was
lost — produces the *same* Vault 403 on that write, so the policy scope
is not the only thing to check. Since evoila/meho#2652 the broker
disambiguates the two before answering: when Vault answers the write
with a **403** it fires `auth/token/lookup-self` on the same token
(Vault answers that endpoint for a live token whose policy set grants
`read` on it — the built-in `default` policy does, and the mint command
below attaches it — and 403s for an invalid one) and stamps the outcome
on the raised error. **Keep that capability reachable:** a live token
minted with `-no-default-policy` and no explicit
`auth/token/lookup-self` grant also 403s the probe, so it would be
reported dead when the real fault is the policy. The `meho-scheduler`
policy below grants it explicitly rather than relying on `default`.
Only a 403 on the probe condemns the token — any other Vault
status (503 sealed, 502 upstream, 500, 429 standby) says nothing about
it, so an outage keeps the policy-scope wording rather than ordering a
needless re-mint. A dead token then
surfaces as `scheduler_vault_token_invalid: the scheduler Vault
token is invalid or expired …` on every surface — REST detail, MCP
`-32602` message, and the `/ui/agents/principals` register banner —
naming the **re-mint**, not the policy. A live token keeps the
policy-scope wording above unchanged. The probe is diagnosis only: the
write is never retried. See the two rows in *Failure modes* below.

How Vault reads the wildcards in these policies: `*` is only special
as the **last** character of a path — `secret/data/meho/*` means
"everything below `meho/`, at any depth". A `+` matches **one** path
segment of any name: `secret/data/agents/+/credentials` covers
`secret/data/agents/<tenant>_<client>/credentials`. `**` is not a Vault
pattern at all, and a `*` in the middle of a path is a plain character.
See the [Vault policy docs](https://developer.hashicorp.com/vault/docs/concepts/policies).

```hcl
# Policy: meho-scheduler
# KV v2 splits the secret value (/data/) from its metadata (/metadata/).
# The write path mints + updates the value; the metadata read is needed
# for create_or_update_secret's check-and-set bookkeeping.
path "secret/data/agents/+/credentials" {
  capabilities = ["create", "read", "update"]
}
path "secret/metadata/agents/+/credentials" {
  capabilities = ["read"]
}
# Only with the agent session store on: the object storage keys at
# config.sessionStore.credentialsVaultPath (docs-site/guides/agent-sessions.md).
path "secret/data/services/session-store" {
  capabilities = ["read"]
}
# The dead-token probe (evoila/meho#2652) reads lookup-self after a 403
# on the write. The built-in `default` policy already grants this, but
# granting it explicitly keeps the probe sound for a token minted with
# `-no-default-policy` — without it a live token 403s the probe and gets
# reported dead.
path "auth/token/lookup-self" {
  capabilities = ["read"]
}
```

Mint the token bound to that policy and feed it to the backplane Pod as
`VAULT_SCHEDULER_TOKEN` (e.g. a long-lived periodic token, or a token a
Vault Agent sidecar renews into the env var):

```bash
vault policy write meho-scheduler meho-scheduler.hcl
vault token create -policy=meho-scheduler -period=768h -field=token
```

Substitute the path prefix if you set a non-default
`SCHEDULER_AGENT_VAULT_PATH_PATTERN`. Unset `VAULT_SCHEDULER_TOKEN`
disables the Vault path entirely — the scheduler then falls back to the
fixed `MEHO_AGENT_SECRET_{tenant_id}_{client_id}` env-var convention (an *unset*
token is not an error for the scheduler; an *under-scoped* one is).
The register of a new agent login needs the token: without it the
register answers `503 agent_secret_store_not_set` (REST and console;
the same text over MCP) and makes nothing in Keycloak, because a login
whose secret is stored nowhere could never sign in. Its audit row says
`secret_stored: false`; a register that worked says `secret_stored: true`.
It also says `true` when the secret reached Vault and a later step failed
(for example the database insert), because the secret is then in Vault.

#### Token renewal — the periodic-token fuse (#2328)

The `-period=768h` above mints a **periodic** token. A Vault periodic
token expires `period` after its **last renewal** — so a token that is
never renewed carries a built-in ~32-day fuse: when it blows, every
Vault-first credential read returns 403 and the scheduler silently skips
every fire.

Since #2328 the backplane renews the token itself: it fires a
best-effort `auth/token/renew-self` after every successful agent-secret
read/write, so at scheduler-tick frequency a periodic token with any
sane `period` never expires while the pod runs. It also runs
`auth/token/lookup-self` at startup and hourly and logs a dead or
unreachable token loudly (`scheduler_vault_token_dead` /
`scheduler_vault_token_unreachable`); the healthy path logs
`scheduler_vault_token_verified` with the token's `ttl` / `expire_time`.
Watch `expire_time` advance across renewals to confirm the loop is
alive:

```bash
vault token lookup -accessor "$ACCESSOR"   # expire_time should advance
```

For this to work the policy must allow the token to renew itself. The
default `token/renew-self` capability is granted to every token, so no
policy change is required; a policy that explicitly `deny`s
`auth/token/renew-self` breaks renewal (the WARN
`scheduler_vault_token_renew_failed` surfaces it).

**Re-mint without a pod restart.** A token fed via the
`VAULT_SCHEDULER_TOKEN` env var is frozen for the pod's lifetime — a
re-mint requires patching the Secret and restarting the pod. To let a
Vault Agent sidecar (or an operator) re-mint the token live, point
`VAULT_SCHEDULER_TOKEN_FILE` at the sidecar's token sink file instead:
the scheduler re-reads that file on **every** use, so a rewritten token
is picked up without a restart. When both are set the file wins; an
unreadable/empty file falls through to `VAULT_SCHEDULER_TOKEN`.

**When the fuse has already blown.** Renewal and the startup/hourly
self-lookup shorten time-to-notice; since #2668 the broker also
**self-heals** a dead token rather than only diagnosing it. When a
Vault-first read or the registration write draws a 403 that
`auth/token/lookup-self` confirms is a dead token, the broker mints a
fresh Vault token by `jwt_login` as the runner principal and retries the
operation once (see *Self-heal* below), so a scheduled fire survives a
dead static token with no operator in the loop. It falls back to the loud
`scheduler_vault_token_invalid` failure — the re-mint remediation,
distinct from the under-scoped-policy message since #2652 — only when the
re-mint *itself* cannot proceed (no runner principal configured, or its
role is refused). The two rows in *Failure modes* below are the decision
table for that fallback.

Also since #2668, renewal no longer rides only on agent-secret traffic:
a dedicated tick-loop timer fires `auth/token/renew-self` on its own
cadence, so an **idle** scheduler still renews. And the startup/hourly
`lookup-self` now also emits a loud `scheduler_vault_token_will_expire`
`ERROR` when the token is non-renewable or carries an `explicit_max_ttl`
— it will die despite renewal, so mint it `-period=768h` as above.

#### Self-heal — headless re-mint via the runner principal (#2668)

The self-heal above needs a Vault identity the scheduler can obtain
**without an operator or an interactive session** — background dispatch
runs unattended. It reuses the check-runner principal (surface 7 below,
#2642): a confidential Keycloak client whose OAuth `client_credentials`
grant mints a runner JWT with no human in the loop, which Vault's JWT auth
method exchanges for a fresh token. The whole chain is headless:

1. **Keycloak `client_credentials`** — the backplane mints the runner
   principal's access token from `CHECK_RUNNER_CLIENT_ID` /
   `CHECK_RUNNER_CLIENT_SECRET`
   ([`auth/runner_identity.py`](../../backend/src/meho_backplane/auth/runner_identity.py)),
   the same grant the agent-principal path uses. No user session, no
   `gcloud` / browser login, nothing that expires out from under a
   long-running loop.
2. **Vault `jwt_login`** — the broker logs that JWT into Vault's JWT auth
   method under `role = VAULT_CHECK_RUNNER_ROLE or VAULT_OIDC_ROLE` (the
   #2757 fallback), yielding a fresh Vault token.
3. **Retry once** — the failed read/write re-runs against the re-minted
   token; only if the re-mint itself fails does the loud
   `scheduler_vault_token_invalid` path stand.

Reproduce it by hand — no interactive session at any step:

```bash
# 1. Keycloak client_credentials -> runner JWT (confidential client).
RUNNER_JWT=$(curl -sS -X POST \
  "$KEYCLOAK_ISSUER_URL/protocol/openid-connect/token" \
  -d grant_type=client_credentials \
  -d client_id="$CHECK_RUNNER_CLIENT_ID" \
  -d client_secret="$CHECK_RUNNER_CLIENT_SECRET" \
  | jq -r .access_token)

# 2. Vault jwt_login under the runner role -> fresh Vault token
#    (auth/<mount>/ is the dedicated JWT mount from surface 1;
#    VAULT_OIDC_MOUNT_PATH selects it, default `jwt`).
vault write -field=token "auth/${VAULT_OIDC_MOUNT_PATH:-jwt}/login" \
  role="${VAULT_CHECK_RUNNER_ROLE:-$VAULT_OIDC_ROLE}" jwt="$RUNNER_JWT"
```

**Provision the runner role to reach the agent-credentials path.** The
re-minted token authenticates as the runner principal, so the role it logs
in with (`VAULT_CHECK_RUNNER_ROLE`, else `VAULT_OIDC_ROLE`) must itself
grant the scheduler's capabilities — `create` / `read` / `update` on
`secret/data/agents/+/credentials` — or the retry 403s just like the dead
static token did. The scheduler adds **no** dedicated role knob (#2668
reuses the landed identity); when you scope a dedicated
`VAULT_CHECK_RUNNER_ROLE` (surface 7, Option A), attach the
`meho-scheduler` policy's agent-credentials grants to its policy so the
self-heal can complete the read/write it re-mints for.

This is the supported answer for an adopter whose scheduled dispatch has
no durable identity — e.g. a scheduled investigator that ties its JWT to
an interactive user session that expires: point it at the
`client_credentials` runner principal instead.

### 7. Bounding the check-runner principal (#2642)

Only relevant if you set the chart's `checkRunner.*` block (the in-process
sensor check-runner's service principal) on a `credentialBackend: vault`
install. **Do this first — enabling `checkRunner.*` without it widens what
background dispatch can read.**

**The backplane enforces it.** With a runner principal
(`CHECK_RUNNER_CLIENT_ID` / `CHECK_RUNNER_CLIENT_SECRET`) and `VAULT_ADDR`
set, the check runner does not start unless `VAULT_CHECK_RUNNER_ROLE`
names a role of its own (not the same as `VAULT_OIDC_ROLE`). It logs
`sensor_runner_refused` and no Sensor is evaluated. So use Option A below
and set `VAULT_CHECK_RUNNER_ROLE` (for example through the chart's
`extraEnv`), or turn `checkRunner.enabled` off. Each Vault read the runner
makes is also checked against the sensor's tenant subtree
(`VAULT_KV_TENANT_SCOPE_PREFIX`), so give each tenant's Sensor secrets a
path under that tenant.

**Event intake uses the same role.** The inbound event endpoint
(`POST /api/v1/events/ingest/{source_slug}`) reads each event source's
secret with the runner's token too, so it logs in under
`VAULT_CHECK_RUNNER_ROLE` as well. The runner's policy must therefore
cover the event source secrets. MEHO stores them at
`tenants/<tenant_id>/event-sources/<slug>` under the `secret` mount, so
the policy needs `read` on `secret/data/tenants/+/event-sources/*` (and
the matching `secret/metadata/...` path). Without it, every event source
with a secret answers 503 and the sender keeps retrying.

**The hourly topology refresh uses the same role** for a target with a
`background_secret_ref`. Give the runner's policy `read` on those paths only,
for example `secret/data/tenants/+/background/*`. Do not give it the paths of
the targets' main logins for this.

Role `meho-mcp` above accepts a token that carries
`aud=<keycloak-audience>` from the addresses MEHO uses, and its policy is
the per-tenant policy of surface 3. `check_runner_jwt()` mints the
runner's token with `audience=KEYCLOAK_AUDIENCE`
(`backend/src/meho_backplane/auth/runner_identity.py`), and the realm
recipe in [`docs/deploying.md`](../deploying.md) tells you to give the
client the matching audience mapper. To keep the runner's reads to the
secrets that Sensors evaluate, give the runner a role of its own, as
below.

Pick one of two guardrails before enabling the flag.

**Option A (preferred) — a distinct audience, a dedicated role, and
`VAULT_CHECK_RUNNER_ROLE`.** Give the runner client its own audience mapper
(e.g. `meho-check-runner`) **instead of** the backplane audience mapper the
realm recipe asks for, provision a separate role + policy scoped to the
secrets Sensors actually evaluate, and point the backplane at that role with
`VAULT_CHECK_RUNNER_ROLE` (#2757). *Instead of*, not *in addition to*: Keycloak's Audience protocol
mapper calls `token.addAudience(...)`, so mappers accumulate — a runner
client carrying both mappers still emits `aud` containing
`<keycloak-audience>`, and `meho-mcp` keeps accepting it because
`bound_audiences` matches if *any* audience in the token matches.

```bash
vault policy write meho-check-runner - <<'EOF'
path "secret/data/meho/sensors/*" {
  capabilities = ["read"]
}
path "secret/metadata/meho/sensors/*" {
  capabilities = ["read"]
}
# Event source secrets: the inbound event intake reads them under this
# role too (see "Event intake uses the same role" above).
path "secret/data/tenants/+/event-sources/*" {
  capabilities = ["read"]
}
path "secret/metadata/tenants/+/event-sources/*" {
  capabilities = ["read"]
}
EOF

vault write auth/jwt/role/meho-check-runner \
  role_type=jwt \
  user_claim=sub \
  bound_audiences=meho-check-runner \
  bound_subject=<runner-client-service-account-sub> \
  policies=meho-check-runner \
  token_ttl=1h
```

Substitute the subtree your Sensors' `secret_ref`s actually live under and
keep the event source paths. Then
set `VAULT_CHECK_RUNNER_ROLE=meho-check-runner` on the backplane (the runner
already stores its service-account `sub` next to its secret, ready for the
`bound_subject` line above). The backplane resolves this role **only** for
the logins that present the runner's token: the in-process check-runner's
background dispatch (#2757), the inbound event intake's secret read, and the
topology refresh of a target with a background login (#7447).
Interactive and operator logins keep `VAULT_OIDC_ROLE` (`meho-mcp`)
untouched. That removes
the old single-role tradeoff — the shared role never sees the runner, and the
interactive path never sees the narrow role, so neither has to be widened for
the other. Every mis-wiring fails closed: the runner token is rejected by
`meho-mcp` on audience once the mapper is swapped, an operator token is
rejected by the dedicated role's `bound_subject`, and either denial surfaces
`VaultRoleDeniedError` so the Sensor evaluates `unknown` — never a silent
fall back to the wide role.

Verify the split end-to-end (this is the #2757 acceptance check):

```bash
# 1. A credentialed Sensor evaluates to a real state (not `unknown`) under
#    the scoped role. After a dispatch tick, read the Sensor's latest state
#    from the console (`/ui/checks`) or `GET /api/v1/sensors`: an evaluated
#    `ok` / `degraded` / `critical` proves the dedicated role resolved and
#    read the secret. An `unknown` whose evidence names a Vault role denial
#    means the dedicated policy or `bound_subject` is still too narrow.

# 2. The interactive path still logs in under the wide role — expect a token,
#    then a normal operator-context read of any target credential:
vault write auth/jwt/login role=meho-mcp jwt="$OPERATOR_TOKEN"

# 3. The dedicated role cannot read outside the Sensors' subtree — least
#    privilege holds. Log in as the runner, then attempt an out-of-subtree
#    read; expect a 403 permission-denied:
vault write auth/jwt/login role=meho-check-runner jwt="$RUNNER_TOKEN"
VAULT_TOKEN=<issued-runner-token> vault kv get secret/meho/targets/<a-target>

# 4. Event intake still works under the scoped role. Send a signed event to
#    an event source that has a secret and expect 202. A 503 means the
#    policy does not cover `secret/data/tenants/+/event-sources/*`.
```

**Option B — tighten `meho-mcp` so it does not accept the runner.** Vault's
`bound_*` parameters are allowlists and have no negation, so "reject the
runner" has to be written as "require a claim value only an operator token
carries". The runner's token then fails role validation and cannot resolve
target credentials at all — i.e. today's carve-out is kept, and credentialed
Sensors stay `unknown` on Vault.

**`preferred_username` with a `*` glob is not that restriction.** Under
`bound_claims_type=glob` Vault reads bound values as globs "with `*`
matching any number of characters"
([JWT auth API][vault-jwt-api]), so `{"preferred_username":"*"}` is
satisfied by any value that is present at all. Keycloak's
`client_credentials` grant issues the token as the client's own
service-account user, whose username is `service-account-` + the client id
(`ServiceAccountConstants.SERVICE_ACCOUNT_USER_PREFIX`, applied by
`ClientManager` when service accounts are enabled), so the runner's token
carries an ordinary non-empty `preferred_username` and matches the glob.
Applying that recipe overwrites the live role and leaves it accepting
exactly what it accepted before.

Bind on a value the runner's service account does not have. The portable
choice is a dedicated realm role, reached through a JSON pointer because
Keycloak nests realm roles under `realm_access.roles`:

```bash
# Realm side, once. Creating the role is not enough — an unassigned role
# never appears in anyone's token, so applying the Vault binding below on
# its own locks out every operator AND the /api/v1/health federation proof.
kcadm.sh create roles -r <realm> -s name=meho-operator

# Assign it. Per group (preferred — one place to add and remove operators):
kcadm.sh add-roles -r <realm> --gname meho-operators --rolename meho-operator
# …or per user:
kcadm.sh add-roles -r <realm> --uusername <operator> --rolename meho-operator

# Do NOT assign it to the check-runner client's service-account user
# (service-account-<CHECK_RUNNER_CLIENT_ID>). Service accounts carry
# realm_access.roles too (default-roles-<realm>, offline_access, …), so the
# claim's *presence* proves nothing; only this specific value does.

vault write auth/jwt/role/meho-mcp - <<'JSON'
{
  "role_type": "jwt",
  "user_claim": "sub",
  "bound_audiences": "<keycloak-audience>",
  "bound_claims": {"/realm_access/roles": "meho-operator"},
  "token_bound_cidrs": ["<meho-address-1>", "<meho-address-2>"],
  "policies": "meho-mcp",
  "token_ttl": "5m"
}
JSON
```

The request goes in as JSON on stdin (the `-` argument). `bound_claims` is
a map, and the `key=value` form of `vault write` can only send a string
for it, which Vault rejects. The JSON sets `token_bound_cidrs` and
`token_ttl` to the values of surface 2, so the role keeps MEHO's addresses
and its 5-minute token.

Note what is deliberately **absent**: no `bound_claims_type`. Its default is
`string`, under which bound values "will be treated as literals and must
match exactly" ([JWT auth API][vault-jwt-api]). Vault normalises both the
bound value and the claim to lists and accepts when any bound value equals
any claim value, so against Keycloak's `realm_access.roles` **array** this
reads as "the token's realm roles must contain exactly `meho-operator`".

If every operator reaches the backplane through a known set of Keycloak
clients, an exact `azp` allowlist is equivalent and needs no new role —
`azp` is "the OAuth client the token was issued for"
(`JsonWebToken.issuedFor`), so it is `CHECK_RUNNER_CLIENT_ID` on the
runner's token and the operator-facing client id on an operator's:

```json
  "bound_claims": {"azp": ["<operator-facing-client-id>", "<cli-client-id>"]},
```

With the `MCP_CLIENT_PER_TOOL_KIND` switch on, the Claude Code plugin and
the Claude Desktop extension sign in with their own clients, `meho-mcp-code`
and `meho-mcp-desktop`. Their tokens carry that client as `azp`. Add both to
the list, next to `meho-mcp`, before you turn the switch on. Otherwise the
two tools cannot read Vault through MEHO:

```json
  "bound_claims": {"azp": ["meho-mcp", "meho-mcp-code", "meho-mcp-desktop", "<cli-client-id>"]},
```

Either binding gates **every** `meho-mcp` login, not only the runner's —
including the `/api/v1/health` federation proof, which dispatches
`vault.kv.read` under the calling operator's own JWT. An operator without
the role (or arriving through an unlisted client) then cannot log in at
all: the JWT method answers a bound-claims mismatch with a **400** whose
body names the claim, and MEHO surfaces that as `vault.reachable=false`
with a `login_failed:` detail. Grant the role to everyone who legitimately
reads Vault through MEHO *before* you apply the binding.

Verify against real tokens before relying on it. Read what the runner
actually carries first — a binding on a claim the runner happens to satisfy
is the failure mode this section exists to prevent:

```bash
# 1. The runner token's claims (the same decoder works for either token).
#    Expect preferred_username = "service-account-<runner-client-id>",
#    azp = the runner client id, and realm_access.roles WITHOUT
#    meho-operator.
python3 - "$RUNNER_TOKEN" <<'PY'
import base64, json, sys
payload = sys.argv[1].split(".")[1]
payload += "=" * (-len(payload) % 4)
claims = json.loads(base64.urlsafe_b64decode(payload))
print(json.dumps({k: claims.get(k) for k in ("azp", "preferred_username", "realm_access")}, indent=2))
PY

# 2. What Vault does with it. Option B is in force when this fails with
#    `error validating claims: claim "/realm_access/roles" does not match
#    any associated bound claim values` rather than returning a token. A
#    token here means the binding is not constraining — go back to step 1.
vault write auth/jwt/login role=meho-mcp jwt="$RUNNER_TOKEN"

# 3. The operator side, which the assignment step above is what makes work.
#    Re-run the step-1 decoder against $OPERATOR_TOKEN and confirm
#    realm_access.roles DOES contain meho-operator, then prove the login
#    still succeeds — otherwise you have locked out the interactive path and
#    /api/v1/health with it.
vault write auth/jwt/login role=meho-mcp jwt="$OPERATOR_TOKEN"
```

[vault-jwt-api]: https://developer.hashicorp.com/vault/api-docs/auth/jwt

### 8. Per-target teardown role (#3274)

Surfaces 1–7 give every operator one shared Vault role (`meho-mcp`) whose
policy is the ACL for **all** vault dispatch. A governed **teardown** that
must `vault.kv.delete` credential subtrees needs `update` on those paths —
but widening `meho-mcp` to grant that would hand every operator (and the
`/api/v1/health` federation read) standing delete on the credential store.
The narrow-role alternative (aligned with the management-plane-lockdown
principle: a dedicated role over widening the main identity) is a **second,
dedicated role selected per target**.

The backplane seam is per-target role resolution (evoila/meho#3274): a vault
`Target` may carry the role — and, optionally, the JWT auth mount it lives on
— in its `extras`, and the connector logs in under that role instead of
`meho-mcp` for dispatch against that target. It is JWT-federated exactly like
`meho-mcp`: the operator's runtime JWT is forwarded to `auth/<mount>/login`
under the role, the role's policy is the ACL, and **no credential is stored on
the target** (`secret_ref` stays `NULL`).

**Consumer side (provision the role + register the target):**

```bash
# 1. Policy: read + update ONLY the credential subtrees the teardown deletes.
#    (Two subtrees in the lab; adjust to your layout. `update` on the KV-v2
#    `delete/` path is what authorizes a version soft-delete — NOT `data/`;
#    see connector-vault-policy.md §6.1.)
#    To also let the teardown PERMANENTLY remove those secrets
#    (`vault.kv.metadata.delete`, evoila/meho#3424), add the two
#    `secret/metadata/...` lines: `delete` removes every version and the
#    metadata, `read` lets the op check the path before and after.
vault policy write meho-teardown - <<'HCL'
path "secret/data/ops/*"    { capabilities = ["read"] }
path "secret/delete/ops/*"  { capabilities = ["update"] }
path "secret/metadata/ops/*" { capabilities = ["read", "delete"] }
path "secret/data/lab/*"    { capabilities = ["read"] }
path "secret/delete/lab/*"  { capabilities = ["update"] }
path "secret/metadata/lab/*" { capabilities = ["read", "delete"] }
HCL

# 2. Role on the SAME JWT auth mount as meho-mcp (dedicated mount per surface
#    1; the lab's is `jwt-meho`), same bound_audiences, its own policy.
vault write auth/jwt-meho/role/meho-teardown \
  role_type=jwt user_claim=sub \
  bound_audiences=<keycloak-audience> \
  policies=meho-teardown token_ttl=1h

# 3. Register a backplane target that selects the role. secret_ref is NULL
#    (JWT-federated); version may be null (resolves via the connector's
#    wildcard registration). The role/mount ride the target's extras.
#    Only a platform admin may set or change `vault_role` and
#    `vault_mount` (through REST, the UI import or `targets.register`).
meho targets add vault-teardown \
  --product vault --host <vault-host> --no-secret-ref \
  --extra vault_role=meho-teardown \
  --extra vault_mount=jwt-meho
```

**More than one tenant on the install?** Tie every extra role to one
tenant, the same way the per-tenant roles of `VAULT_OIDC_ROLE_BY_TENANT`
are tied. Add `bound_claims` with the tenant id to the role, so that only
a login token of that tenant may use it. The request goes in as JSON on
stdin, because `bound_claims` is a map and the `key=value` form of
`vault write` cannot carry one:

```bash
vault write auth/jwt-meho/role/meho-teardown - <<'JSON'
{
  "role_type": "jwt",
  "user_claim": "sub",
  "bound_audiences": "<keycloak-audience>",
  "bound_claims": {"tenant_id": "<tenant-id>"},
  "policies": "meho-teardown",
  "token_ttl": "1h"
}
JSON
```

`tenant_id` is the claim MEHO reads the tenant from
(`JWT_TENANT_CLAIM_NAME`, default `tenant_id`). A role with
`bound_audiences` only accepts every MEHO login token, from any tenant.
Check first that every login that uses the role carries `tenant_id`, also
the service logins.

The reserved `extras` keys are the frozen contract:

| key | required | meaning | fallback when absent |
|---|---|---|---|
| `vault_role` | yes (on a teardown target) | JWT role to log in under | `settings.vault_oidc_role` (`meho-mcp`) |
| `vault_mount` | optional | JWT auth-method mount the role lives on | `settings.vault_oidc_mount_path` |

Both keys need `platform_admin` on the caller that sets or changes them. A
`tenant_admin` may still update the target's other fields, and may re-send
the same two values; a request that adds, changes or removes one of them
gets HTTP 403 `vault_login_role_requires_platform_admin`.

Fail-closed: if the role is denied (mis-scoped policy, wrong `bound_*`), the
dispatch surfaces `VaultRoleDeniedError` — it never silently widens back to
`meho-mcp`. The park-time capability preflight runs under the resolved role
too, so the approval banner reflects the role that will actually execute.
Verified end-to-end in a lab deployment:
policy `meho-teardown` + role `auth/jwt-meho/role/meho-teardown` soft-deleted a
scratch KV version through the connector, was denied outside its two subtrees,
and left `meho-mcp` byte-identical.

**Tenant secrets.** The example policy above has no rule for
`secret/tenants/`. To let a teardown role remove a finished tenant's
secrets, add the tenant-folder rules from
[`vault-remove-tenant.md`](./vault-remove-tenant.md) step 2. That page
also says which role deletes the tenant's login role, policy and groups,
and in which order.

## Verification

Commands 1 to 4 read Vault's configuration. Run them with a Vault
administrator login: the policies of this guide do not grant these reads.
Run command 5 with the operator's login: log in with the operator's
Keycloak identity or a service-account JWT bound to the same role, from an
address in `token_bound_cidrs` (for example, from a MEHO pod). The role
refuses a login from any other address. A working operator login also
shows that the address binding covers that address.

```bash
# 1. JWT auth method exists with correct discovery URL
#    (auth/jwt/ — the dedicated mount, NOT auth/oidc/). Administrator login.
vault read -format=json auth/jwt/config \
  | jq '.data | {oidc_discovery_url, default_role}'

# 2. Role exists with correct audience binding. Administrator login.
vault read -format=json auth/jwt/role/meho-mcp \
  | jq '.data | {bound_audiences, user_claim, role_type, policies, token_bound_cidrs, token_ttl}'
# Expect: token_bound_cidrs covers MEHO's addresses, token_ttl is 300.

# 3. Policy grants read on the health test secret (surface 5).
#    Administrator login.
vault policy read meho-mcp

# 4. KV mount is v2 at the expected prefix. Administrator login.
vault secrets list -format=json \
  | jq '."secret/" | {type, options}'
# Expect: type="kv", options.version="2"

# 5. Federation-proof fixture exists and the operator login reads it.
#    Operator login.
vault kv get -format=json secret/meho/test/federation \
  | jq '.data.metadata.version'
# Expect: a positive integer (the KV-v2 version number).
# A "No value found at secret/data/meho/test/federation" error is
# the smoking gun for missing surface #5.

# 6. Scheduler token can WRITE agent credentials (the surface most
#    easily under-provisioned). Run with the scheduler service token:
vault token capabilities "$VAULT_SCHEDULER_TOKEN" \
  secret/data/agents/example/credentials
# Expect: a set including "create" and "update" (e.g.
# "create read update"). A bare "read" is the live cause of
# meho_agent_principals_register failing — widening the policy to
# include create+update unblocks registration with no code change.
```

When commands 1-5 all return non-error output and the JSON
extractions are populated, the backplane's federation chain has
everything it needs from Vault.

## Failure modes the consumer should expect

| Failure | Diagnostic on the producer side | Consumer-side fix |
| --- | --- | --- |
| `/api/v1/health` returns `vault.reachable=false`, `detail="login_failed: VaultUnreachableError"` | TCP / TLS / timeout to `VAULT_ADDR`. The readiness probe `/ready` also reports `vault` as unhealthy. | Verify `VAULT_ADDR` resolves and is reachable from the backplane Pod's network policy (egress to Vault is in the chart's NetworkPolicy by default — check `networkPolicy.vaultCIDR`) |
| `/api/v1/health` returns `vault.reachable=false`, `detail="login_failed: VaultRoleDeniedError"` | Vault accepted the connection but rejected the JWT for the configured role. | Verify surface 2 (role binding). Most often: `bound_audiences` doesn't match the audience the backplane is forwarding (cross-check `KEYCLOAK_AUDIENCE` env var against `vault read auth/jwt/role/meho-mcp`). The address binding is another cause: compare `remote_address` in the Vault audit log with `token_bound_cidrs` of the role, and bind a range that covers that address |
| `/api/v1/health` returns `vault.reachable=false`, `detail="login_failed: …"`; Vault server log shows `error configuring token validator: unsupported config type` | The `meho-mcp` `role_type=jwt` role was created on an `auth/oidc/` mount that's in OIDC-login mode. Vault (≥1.21.2) refuses `role_type=jwt` on an OIDC-configured mount. | Move the JWT method + role to a **dedicated mount** per surface 1 (`vault auth enable -path=jwt jwt`) and set `VAULT_OIDC_MOUNT_PATH` to match. Do not co-locate with an interactive-OIDC-login mount. (evoila/meho#553) |
| `/api/v1/health` returns `vault.reachable=true`, `vault.read_ok=false`, `detail="read_failed: InvalidPath"` | **Missing surface 5** — federation-proof KV path doesn't exist. | Run the provisioning command from surface 5 above |
| `/api/v1/health` returns `vault.reachable=true`, `vault.read_ok=false`, `detail="read_failed: Forbidden"` | **Missing surface 3** — policy doesn't grant read on the health test secret. | Verify surface 3 (`vault policy read meho-mcp`); the policy must include both `secret/data/meho/test/federation` and `secret/metadata/meho/test/federation` |
| `/api/v1/health` returns `vault.reachable=true`, `vault.read_ok=false`, `detail="read_failed: KeyError"` or `read_failed: TypeError` | Vault returned an unexpected payload shape — KV-v1 mount instead of v2, proxy mangling the response, etc. | Verify surface 4 (KV v2 mount); the mount must be type `kv` with `options.version="2"` |
| Agent-principal registration fails — REST `502 scheduler_vault_write_error`, or MCP `meho_agent_principals_register` JSON-RPC `-32602` "scheduler Vault write failed" — while reads/listing still work | **Under-scoped surface 6** — `VAULT_SCHEDULER_TOKEN` policy grants read but not write on the agent-credentials path, so the secret-mint write is denied (Vault 403). The backplane probed `auth/token/lookup-self` after that 403 and did **not** get a 403 back, so the token is live (or Vault could not answer the probe — check for an outage first) and the policy is the remaining fault. Reads stay healthy because the read path is read-only-sufficient. | Verify surface 6 (`vault token capabilities "$VAULT_SCHEDULER_TOKEN" secret/data/agents/<name>/credentials`); widen the `meho-scheduler` policy to include `create`+`update` on `secret/data/agents/+/credentials` |
| Agent- or runner-principal registration fails with `scheduler_vault_token_invalid: the scheduler Vault token is invalid or expired …` (REST 502 detail, MCP `-32602` message, `/ui/agents/principals` register banner) | **Dead surface-6 token** — the `VAULT_SCHEDULER_TOKEN` value was revoked, hit its TTL, or is a periodic token whose lease lapsed (a `-period=768h` token expires that long after its *last* renewal, so a scheduler that was down for a month comes back with a dead token). Vault answers both this and the under-scoped-policy case with a 403; the backplane told them apart by getting a 403 from `auth/token/lookup-self` too. **Policy, path pattern, and mount are irrelevant here — do not widen the policy.** | Confirm with `VAULT_TOKEN="$VAULT_SCHEDULER_TOKEN" vault token lookup` (errors on a dead token). Re-mint against the same policy with the surface-6 command above (`vault token create -policy=meho-scheduler -period=768h -field=token`), then update the deployment secret the backplane reads (`VAULT_SCHEDULER_TOKEN`, or the file `VAULT_SCHEDULER_TOKEN_FILE` points at). The file sink is re-read on every use, so a Vault-Agent sidecar rewrite needs no pod restart; an env-var change does need a rollout. Watch the `scheduler_vault_token_verified` log event (`ttl_seconds` / `expire_time`) to confirm recovery |

## References

- Scheduler service-token read/write path (surface 6): [`docs/codebase/scheduler.md`](../codebase/scheduler.md), [`backend/src/meho_backplane/scheduler/vault_credentials.py`](../../backend/src/meho_backplane/scheduler/vault_credentials.py)
- Producer-side handler: [`backend/src/meho_backplane/api/v1/health.py`](../../backend/src/meho_backplane/api/v1/health.py)
- Producer-side Vault client: [`backend/src/meho_backplane/auth/vault.py`](../../backend/src/meho_backplane/auth/vault.py)
- Backplane settings (env-var contract): [`backend/src/meho_backplane/settings.py`](../../backend/src/meho_backplane/settings.py)
- Smoke leg #4 contract: [`../acceptance/smoke.md`](../acceptance/smoke.md)
- Dedicated-jwt-mount correction: [evoila/meho#553](https://github.com/evoila/meho/issues/553)
- Vault JWT/OIDC auth docs: <https://developer.hashicorp.com/vault/docs/auth/jwt> (note: the **JWT** method — `role_type=jwt` — is distinct from OIDC-login mode on the same backend)
