<!--
SPDX-License-Identifier: Apache-2.0
Copyright (c) 2026 evoila Group
-->

# Keycloak tenant-claims recipe — `tenant_id` + `tenant_role` protocol mappers

> Cross-repo handshake between `evoila/meho` (this repo, producer of the
> v0.2 backplane that **reads** `tenant_id` + `tenant_role` from the
> JWT) and the operator's Keycloak realm (consumer side; not a single
> repo — every MEHO deployment has its own realm).
>
> This page is the upstream-side **tracker** for the realm-side
> configuration each consumer must apply before deploying the v0.2
> backplane. The configuration itself is operator-applied in the
> Keycloak Admin Console (or the consumer's own IaC); what lives here
> is the recipe the operator follows and the verification commands
> either side can run to prove the contract holds.

**Built-in Keycloak.** With the built-in Keycloak
(`coreKeycloak.enabled: true`, the chart default since 0.45.0), the realm
file already has the three groups, the `MEHO-Platform-Admins` group and
every mapper on this page, on the clients `meho-cli`, `meho-cli-approve`,
`meho-mcp` and `meho-web`. The groups carry `coreKeycloak.firstTenantId`.
You only do [Step 3](#step-3--put-each-person-in-one-group): put each
person in one group. The rest of the recipe is for a Keycloak you bring
yourself.

## Why this doc exists

The v0.2 backplane (Initiative
[#222](https://github.com/evoila/meho/issues/222)) extracts two new
claims from the access token on every authenticated request:

- **`tenant_id`** — UUID of the tenant the operator acts on behalf of;
  used as the row-scoping key on `audit_log` and on every per-tenant
  retrieval / target / convention query that lands in G4–G9.
- **`tenant_role`** — one of `tenant_admin` / `operator` / `read_only`;
  used by the `require_role(min_role)` FastAPI dependency to gate
  routes that change state.

The v0.1 chassis-era access tokens carry only the OIDC standard claim
set (`sub`, `name`, `email`, `aud`, `iss`, `exp`, `iat`, `jti`).
Without `tenant_id` and `tenant_role` added by realm-side protocol
mappers, every v0.2 authenticated request returns
**`401 missing_tenant_claim`**, and operators upgrading from v0.1 to
v0.2 will not know why. This doc is the realm-side recipe that closes
that gap.

The backplane cannot enforce realm configuration; it can only
fail-closed when the claims are absent. This doc is the contract that
specifies what the realm must produce.

## Prerequisites

- Keycloak admin access to the realm where MEHO operators authenticate
  (the realm whose issuer URL is configured as
  `KEYCLOAK_ISSUER_URL` in the backplane's
  [`Settings`](../codebase/backend.md)).
- The realm already issues access tokens to a client whose `aud` claim
  matches the backplane's `KEYCLOAK_AUDIENCE`. v0.1 deployments meet
  this prerequisite — the chassis-era login flow already works.
- One UUID for the tenant. Mint it with `uuidgen` or
  `python3 -c "import uuid; print(uuid.uuid4())"`, and write it down.
  For now each site has one tenant.
- Keycloak version **22+**. This recipe uses only **stock** OIDC
  protocol mappers (no scripts). The Admin Console labels below match
  Keycloak 22 through 26.x.

## The recipe: three groups give the tenant and the role

A person gets their tenant and their role from their Keycloak group.
The full decision is in
[`docs/decisions/login-role-groups.md`](../decisions/login-role-groups.md).
In short:

- The realm has five top-level groups. Each group carries `tenant_id`
  and `tenant_role` as **group attributes** (key-value settings on the
  group).
- Each human login client (`meho-cli`, `meho-cli-approve`, `meho-mcp`,
  and `meho-web` when you use the web console) has two stock
  **User Attribute** mappers. They copy `tenant_id` and `tenant_role`
  into the access token.
- Each person is in **exactly one** of the three groups.

| Group | `tenant_role` |
| --- | --- |
| `MEHO-Readers` | `read_only` |
| `MEHO-Operators` | `operator` |
| `MEHO-Admins` | `tenant_admin` |

All three groups carry the same `tenant_id`.

**Why a User Attribute mapper can read a group attribute.** The stock
User Attribute mapper first looks at the person. When the person has no
value of their own, it takes the value from the person's groups (and
from a parent group when the group has none). This is
`KeycloakModelUtils.resolveAttribute`, which `UserAttributeMapper`
calls — see the
[Keycloak 26.8.1 source](https://github.com/keycloak/keycloak/blob/26.8.1/server-spi-private/src/main/java/org/keycloak/models/utils/KeycloakModelUtils.java#L768-L797)
and the
[mapper that calls it](https://github.com/keycloak/keycloak/blob/26.8.1/services/src/main/java/org/keycloak/protocol/oidc/mappers/UserAttributeMapper.java#L96-L104).
So you need no script and no fixed value. Earlier versions of this page
said the opposite; that was wrong.

### The fast way: `meho admin keycloak bootstrap-clients`

The CLI does Steps 1 and 2 for you, and puts the first admin user in
`MEHO-Admins` and `MEHO-Platform-Admins`. It also adds the
`meho_tenant` attribute and the `meho-tenants` mapper (see
[Several tenants](#several-tenants-the-meho_tenants-list)). Use it for
a new realm. On a realm that already works, update the sign-in clients
and groups one setting at a time, for example with the operation
`keycloak.client.update` or in the admin console: the command sets its
values again on every run and overwrites what an admin changed, such as
the redirect URIs of `meho-mcp` and the `tenant-id` and `tenant-role`
mappers. `--dry-run` reads the realm and prints each change first,
without changing anything.

```bash
KEYCLOAK_ADMIN_PASSWORD=... KEYCLOAK_ADMIN_USER_PASSWORD=... \
meho admin keycloak bootstrap-clients \
  --keycloak-base-url https://keycloak.example.org \
  --realm <realm-name> \
  --admin-username admin \
  --mcp-resource-uri https://meho.example.org/mcp \
  --tenant-id <tenant-uuid> \
  --admin-user-username <first-admin>
```

Then do Step 3 for everyone else. To let people log in with their
company account (AD / LDAP, Entra ID, authentik), see the
[company login recipes](../../docs-site/install/login/index.md). The steps below are the manual path,
and they explain what the command does.

### Step 1 — Create the three groups

For each of the three groups in the table above:

1. **Groups** → **Create group** → **Name:** the group name, exactly
   as written (for example `MEHO-Operators`). Create it at the top
   level, not inside another group.
2. Open the group → **Attributes** → add:
   - `tenant_id` = your tenant UUID;
   - `tenant_role` = the value from the table (`read_only`, `operator`
     or `tenant_admin` — with an underscore, never a hyphen).
3. **Save.**

The same with `kcadm.sh` (the Keycloak admin command line). Run it
after `kcadm.sh config credentials`, with `REALM` and `TENANT_ID` set:

```bash
kcadm.sh create groups -r "$REALM" -s name=MEHO-Readers \
  -s "attributes.tenant_id=[\"$TENANT_ID\"]" -s 'attributes.tenant_role=["read_only"]'
kcadm.sh create groups -r "$REALM" -s name=MEHO-Operators \
  -s "attributes.tenant_id=[\"$TENANT_ID\"]" -s 'attributes.tenant_role=["operator"]'
kcadm.sh create groups -r "$REALM" -s name=MEHO-Admins \
  -s "attributes.tenant_id=[\"$TENANT_ID\"]" -s 'attributes.tenant_role=["tenant_admin"]'
```

The `tenant_id` on the groups is the source of truth for the tenant.
Renaming a group is safe (but the next login then needs the new name).
**Changing `tenant_id` is a breaking change:** every audit row keyed on
the old UUID becomes unreachable.

### Step 2 — Add the two User Attribute mappers

Add two mappers to **each** human login client (`meho-cli`,
`meho-cli-approve`, `meho-mcp`, and `meho-web` when you use the web
console). In the Admin Console: **Clients** → the client →
**Client scopes** → its **dedicated** scope → **Mappers** →
**Add mapper** → **By configuration** → **User Attribute**.

| Setting | `tenant_id` mapper | `tenant_role` mapper |
| --- | --- | --- |
| Name | `tenant-id` | `tenant-role` |
| User Attribute | `tenant_id` | `tenant_role` |
| Token Claim Name | `tenant_id` | `tenant_role` |
| Claim JSON Type | `String` | `String` |
| Add to ID token | off | off |
| Add to access token | **on** | **on** |
| Add to userinfo | on | on |
| Multivalued | off | off |
| Aggregate attribute values | off | off |

**Add to access token** must be on: the backplane reads the access
token. **Add to userinfo** on makes [Check 1](#verification) below
work. Keep **Multivalued** and **Aggregate attribute values** off, so
each claim is one value and not a list (a list is rejected).

The same with `kcadm.sh` for one client (repeat for each client and
each of the two mappers; change `name`, `user.attribute` and
`claim.name`):

```bash
CID=$(kcadm.sh get clients -r "$REALM" -q clientId=meho-cli \
  --fields id --format csv --noquotes)
kcadm.sh create "clients/$CID/protocol-mappers/models" -r "$REALM" -f - <<'JSON'
{
  "name": "tenant-role",
  "protocol": "openid-connect",
  "protocolMapper": "oidc-usermodel-attribute-mapper",
  "config": {
    "user.attribute": "tenant_role",
    "claim.name": "tenant_role",
    "jsonType.label": "String",
    "id.token.claim": "false",
    "access.token.claim": "true",
    "userinfo.token.claim": "true",
    "introspection.token.claim": "true",
    "multivalued": "false",
    "aggregate.attrs": "false"
  }
}
JSON
```

Put the mappers on the clients that **people** use. Do not put them on
a client scope that service accounts or agent clients share: those get
their own claims on their own confidential clients.

### Step 3 — Put each person in one group

For each person who should use MEHO: **Users** → the person →
**Groups** → **Join group** → pick **one** of the three groups. Or with
`kcadm.sh`:

```bash
USER_ID=$(kcadm.sh get users -r "$REALM" -q username=alice \
  --fields id --format csv --noquotes)
GROUP_ID=$(kcadm.sh get groups -r "$REALM" -q search=MEHO-Operators \
  --fields id,name --format csv --noquotes | grep ',MEHO-Operators$' | cut -d, -f1)
kcadm.sh update "users/$USER_ID/groups/$GROUP_ID" -r "$REALM" -n
```

(Avoid the shell names `UID` and `GID`: they are read-only in bash and
zsh.)

The rules:

- **Exactly one group.** A person in two of the three groups is
  refused: the backplane answers `401 multiple_role_groups` and names
  the groups (#4594). Without that check, Keycloak would copy the role
  of whichever group it finds first.
- **No group, no access.** A person in none of the three groups gets no
  `tenant_id`, and the backplane answers `401 missing_tenant_claim`.
- **Leave the person's own `tenant_id` / `tenant_role` /
  `meho_tenant` attributes empty.** A value on the person wins over the
  group, and a `meho_tenant` value on the person is added to their
  tenant list.
- **People must not be able to set these attributes on themselves.**
  Keep **Realm settings → General → Unmanaged Attributes** at
  **Disabled** (the Keycloak default), **Admin can view** or **Admin
  can edit**. With **Enabled**, a person can set their own
  `tenant_role` in the account console, and it wins over their group
  ([Keycloak docs](https://www.keycloak.org/docs/26.8.1/server_admin/#_understanding-managed-and-unmanaged-attributes)).
  Do not add these three names to the user profile as attributes a
  user can edit, and do not let a directory (LDAP) mapper write them.
- **To change a role, move the person to another group.** The change
  applies at the person's next login (or when their current token
  expires).

A company directory (Active Directory, LDAP) or a login system in front
of Keycloak (Entra ID) can fill the groups for you: map the directory
group to one of the three Keycloak groups. The recipes for that are in
the [company login recipes](../../docs-site/install/login/index.md).

### Several tenants: the `meho_tenants` list

One person can be in role groups of several tenants, one role group per
tenant. The design is in
[2026-10-28-several-tenants-per-person.md](../decisions/2026-10-28-several-tenants-per-person.md).
The realm side:

- **The attribute.** Every role group carries `meho_tenant` =
  `<tenant-uuid>:<tenant>:<Role>`, for example
  `3f0c…:main:Operators`. `<tenant>` is a short name (lowercase letters,
  digits, dashes). `<Role>` is `Readers`, `Operators` or
  `Admins`. The three groups of the first tenant keep
  `tenant_id` and `tenant_role` as well.
- **Extra tenants.** Each one gets three groups
  `MEHO-<tenant>-Readers|Operators|Admins` that
  carry **only** `meho_tenant`. No `tenant_id`, no `tenant_role`: an
  older MEHO refuses a person who is only in these groups.
- **The mapper** `meho-tenants`, on the clients people log in with:
  stock User Attribute mapper, **User Attribute** `meho_tenant`,
  **Token Claim Name** `meho_tenants`, **Claim JSON Type** `String`,
  **Multivalued** on, **Aggregate attribute values** on, access token
  and userinfo on, ID token off. Keycloak then lists the value of every
  group of the person.
- **The standard setups make all of this, safe to run twice.**
  `meho admin keycloak bootstrap-clients --tenant-name <name>` names the
  first tenant (default `main`), and `--add-tenant <name>
  [--add-tenant-id <uuid>]` adds one tenant's three groups. The built-in
  Keycloak reads `coreKeycloak.tenantName` and the list
  `coreKeycloak.tenants` (`{name, id}` each).
- **A site with one tenant** gets a list with one entry. Every other
  claim stays the same.

MEHO reads the list and works in one current tenant per request. The
steps for an admin are in the guide
[One person in several tenants](../../docs-site/guides/several-tenants.md).

### Team groups for the policy file's bindings

The `bindings` of a tenant's policy file give a team group a group kind
and categories ([policy-bindings.md](../codebase/policy-bindings.md)).
MEHO stores and checks them at import, but the login path applies none. MEHO matches the
group by its full path or by a group attribute, never by its short name.
The realm sends one of the two:

- **Full path:** the group-membership mapper `groups-claim` with
  **Full group path** on. The `groups` claim then holds
  `/MEHO-Operators/Network`. The shipped realm has it off, so the claim
  holds short names, and only attribute bindings match.
- **Group attribute:** each team group carries `meho_group` (for
  example `<tenant>-network`). A stock User Attribute mapper
  `meho-groups`: **User Attribute** `meho_group`, **Token Claim Name**
  `meho_groups`, **Claim JSON Type** `String`, **Multivalued** on,
  **Aggregate attribute values** on, access token on. Keep the person's
  own `meho_group` empty and **Unmanaged Attributes** not **Enabled**, as
  for the other attributes.

A binding never changes the `tenant_role` in the token.

### Upgrading a realm that still has fixed values

Older realms often have **Hardcoded claim** mappers that put the same
`tenant_id` and `tenant_role` into every token of the client. Remove
them:

- **Prefer to update the sign-in clients by hand** (the last point
  below), for example in the admin console and with the operation
  `keycloak.client.update`. Use `meho admin keycloak bootstrap-clients`
  only for a new realm, or for a realm that it set up and that nobody
  changed since.
- **If you run `meho admin keycloak bootstrap-clients` again,** run it
  with `--dry-run` first. It reads the realm and prints each change,
  with the old and the new value. A real run also rewrites the
  redirect URIs, web origins and flow switches of `meho-cli`,
  `meho-cli-approve` and `meho-mcp`, and all seven mappers. It turns
  the fixed-value `tenant-id` and `tenant-role` mappers it made earlier
  into User Attribute mappers, creates the
  three groups, and puts the first admin user in `MEHO-Admins`. It
  prints `[updated] mapper tenant-id (replaced
  oidc-hardcoded-claim-mapper with oidc-usermodel-attribute-mapper)`.
  It does not delete old groups (for example `meho-admins`) or move
  other people. The first admin user stays in the old group too; take
  them out of it once nothing uses it.
- **Pass the same `--tenant-id` as before.** Without it the command
  writes the all-zero UUID to the three groups, which moves everyone to
  another tenant.
- **Or by hand:** delete every Hardcoded claim mapper for `tenant_id`
  or `tenant_role` on the client and on its client scopes, then do
  Steps 1–3.

Before you remove the fixed values, put every person in one of the
three groups. Otherwise they lose access at their next login.

## Verification

Three checks. Run them after applying the recipe and before
considering the realm "v0.2-ready". Checks 1 and 2 prove the realm
half (claims appear on userinfo and on the access token); Check 3
proves the realm + backplane contract end-to-end.

### Check 1 — Claims appear on the userinfo endpoint

The OIDC userinfo endpoint returns the same claims the access token
carries (when the mapper has **Add to userinfo: on**). Easiest
end-to-end check:

```bash
# Mint a token via the device-code flow or any other interactive flow
# the operator normally uses (the meho login CLI, kcadm, curl).
TOKEN="<the access token from the operator's login>"
ISSUER="https://keycloak.example.org/realms/<realm-name>"

curl -sS -H "Authorization: Bearer $TOKEN" \
  "$ISSUER/protocol/openid-connect/userinfo" | jq
```

Expected output (the `sub` / `name` / `email` claims will reflect
the operator; `tenant_id` and `tenant_role` are what this recipe
adds):

```json
{
  "sub": "f:1c4d3...:operator-alice",
  "email": "alice@example.org",
  "name": "Alice Operator",
  "tenant_id": "9b7c2e10-3d44-4f6a-91b5-1de8c7a92f04",
  "tenant_role": "operator"
}
```

If `tenant_id` or `tenant_role` is missing, either the person is in
none of the three groups, or the mapper for that claim is misconfigured
(most likely **Add to access token / userinfo** is off).

### Check 2 — Decoded access token carries the claims

Userinfo reflects the access token's claim set, but the backplane
reads from the access token directly. Spot-check by decoding:

```bash
# Decode the JWT body (no signature verification — we only want to
# confirm the claim shape). JWT payloads are base64url-encoded with
# padding stripped; plain `base64 -d` mishandles both the alphabet
# and the missing padding. Use Python's urlsafe_b64decode and pad
# back to a multiple of 4:
echo "$TOKEN" | cut -d. -f2 | python3 -c '
import base64, json, sys
p = sys.stdin.read().strip()
p += "=" * (-len(p) % 4)
print(json.dumps(json.loads(base64.urlsafe_b64decode(p)), indent=2))
'
```

Expected: a JSON object with `tenant_id` (UUID string) and
`tenant_role` (one of `tenant_admin` / `operator` / `read_only`) at
top level, alongside the standard OIDC claims.

If the access token does not carry the claims but the userinfo
endpoint does, the **Add to access token** toggle on the mapper is
off — fix it on the same screen as the mapper definition.

### Check 3 — `meho status` succeeds against the v0.2 backplane

End-to-end check against a deployed v0.2 backplane (the only check
that proves the contract end-to-end; the first two prove the realm
half).

```bash
meho login                  # interactive Keycloak device-code flow
meho status                 # authenticated probe
# Expected: 200 OK, body shows operator + tenant + role.
```

Failure modes:

- **`401 missing_tenant_claim`** — the access token Keycloak issued
  to `meho login` does not carry one of `tenant_id` / `tenant_role`.
  Re-check Check 1 against the same token.
- **`401 malformed_tenant_claim`** — `tenant_id` is not a UUID
  string. Re-check the `tenant_id` attribute on the group, and the
  mapper's **Claim JSON Type** (must be `String`) and **Multivalued** /
  **Aggregate attribute values** (both off).
- **`401 unknown_tenant_role`** — `tenant_role` is a string but not
  one of `tenant_admin` / `operator` / `read_only`. Most common
  causes: a typo in the group's `tenant_role` attribute (for example
  `read-only` with a hyphen), or a leftover **User Realm Role** mapper
  that forwards realm-role names such as `meho-operator`. Fix the
  attribute ([Step 1](#step-1--create-the-three-groups)) or delete the
  role mapper.

## The `tenant` row is seeded just-in-time — no manual step

There is **no** out-of-band tenant-seed step. You do **not** run a
`psql "INSERT INTO tenant …"` against a fresh deploy, and you do not
need a tenant-provisioning API call before the first write.

The backplane provisions the `tenant` row just-in-time from the
verified `tenant_id` claim. The seed runs in the
`verify_jwt_and_bind` middleware that **every** authenticated route
flows through (via `require_role`), so the **first authenticated
request** whose JWT carries a given `tenant_id` — any verb, reads
and `dry_run` included — triggers an idempotent
`INSERT INTO tenant (id, slug, name) … ON CONFLICT (id) DO NOTHING`
committed before the route runs (G0.8-T1, #628). The `slug` / `name`
default to `tenant-<full-uuid>` (the canonical hyphenated UUID, so
the slug is as unique as the primary key — `tenant.slug` has its own
`UNIQUE` index that `ON CONFLICT (id)` does not guard); that
placeholder is cosmetic and carries no FK — a future v0.3
tenant-provisioning API can rename it without touching any joined
data, and the just-in-time path never overwrites a row that already
exists.

Practical consequences for an operator standing up a v0.2 deploy:

- After the realm recipe above is applied and `meho login` mints a
  token carrying `tenant_id` / `tenant_role`, the **first
  authenticated request** of any kind — a read, a `dry_run` ingest,
  or a real write — seeds the tenant in middleware before the route
  runs. Before #628 the first real write failed with an asyncpg
  `documents_tenant_id_fkey` violation because the `tenant` table
  was empty; that failure mode is gone.
- Because the seed is in middleware, a `dry_run` ingest seeds the
  tenant just like any other authenticated request. A green
  acceptance smoke — even one that only exercises `dry_run` or a
  read endpoint — therefore **does** prove the row exists.
- Concurrent first requests for the same tenant are safe — the
  `ON CONFLICT DO NOTHING` means exactly one row lands regardless of
  how many requests race.

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `401 missing_tenant_claim` on every request | Mapper not on the access token | On the mapper screen, toggle **Add to access token** on |
| `401 missing_tenant_claim` for one person only | The person is in none of the three groups | Put the person in one group ([Step 3](#step-3--put-each-person-in-one-group)) |
| `401 malformed_tenant_claim` | The `tenant_id` mapper has **Aggregate attribute values** or **Multivalued** on (emits a JSON array instead of a single string), or **Claim JSON Type** `int` / `JSON` instead of `String` | Set both toggles off and the type to `String`, then log in again |
| `401 unknown_tenant_role` | The group's `tenant_role` attribute is not exactly `tenant_admin` / `operator` / `read_only` (for example `read-only` with a hyphen), or a leftover **User Realm Role** mapper forwards realm-role names like `meho-operator` | Fix the group attribute ([Step 1](#step-1--create-the-three-groups)); delete the User Realm Role mapper |
| `401 retired_role_group` for one person only | The person's role comes from `MEHO-SA-Operators` or `MEHO-Approvers` (the message names the group) | Move the person to one of the three groups, then log in again |
| `401 multiple_role_groups` for one person only | The person is in two or more of the three groups (the message names them) | Keep the person in exactly one group, then log in again |
| A person gets the wrong role, or a different role from one login to the next | The person has their own `tenant_role` attribute (which wins over the group) | Clear the person's own `tenant_id` / `tenant_role` attributes |
| Every person gets the same role, whatever their group | A **Hardcoded claim** mapper for `tenant_role` or `tenant_id` is still on the client or one of its client scopes | Delete it and add the User Attribute mapper by hand ([upgrading](#upgrading-a-realm-that-still-has-fixed-values)). Use `meho admin keycloak bootstrap-clients` for this only on a new realm. |
| `403 Forbidden` on a route that worked before | The person's `tenant_role` is now below what the route requires (for example they moved to `MEHO-Readers`) | Move the person to the right group. Tokens already issued keep the old role until they expire (or the person runs `meho login` again). |
| Claims appear on userinfo but not on the access token | Mapper has **Add to userinfo: on** but **Add to access token: off** | Toggle both on |
| Mapper changes don't take effect for already-logged-in operators | Cached access tokens are still being sent until they expire | Wait for token expiry (or invoke `meho login` again to mint a fresh token) |

## Side note — the `platform_admin` cross-tenant flag (#1638)

`tenant_role` is scoped **within** a single tenant. A separate,
**optional** boolean claim — `platform_admin` — marks a principal that
holds the cross-tenant *platform* capability (e.g. an MSP operator
managing every tenant). The backplane reads it into
`Operator.platform_admin` and defaults it to **`False`** when the claim
is absent or malformed (fail-closed). The fact counts for a person
only: an agent, service or runner login is never a platform admin,
also when the realm grants it the claim or the realm role. Such a
login has the rights of its own role in its own tenant. The backplane reads the claim only under
the name `platform_admin`.

Recommended shape: the same as `tenant_role`. A top-level group
**`MEHO-Platform-Admins`** carries the attribute `platform_admin` =
`true`, and a **User Attribute** mapper named `platform-admin` on each
login client copies it into the token (`User Attribute: platform_admin`,
`Token Claim Name: platform_admin`, `Claim JSON Type: boolean`,
*Add to access token: on*, *Add to userinfo: on*, *Add to ID token:
off*, Multivalued and Aggregate attribute values off). Only members of
that group carry `"platform_admin": true`. The group gives no tenant and
no role, so a platform admin is also in one of the three groups.
The built-in realm creates both the group and the mapper. Never set
`platform_admin` on a person: a value on the person wins over the
group. The backplane also accepts the
string forms `"true"` / `"false"` for realms whose mapper emits the
claim as a string.

**Alternative source — a realm role, no mapper (`JWT_PLATFORM_ADMIN_ROLE_NAME`).**
Realms that already express platform authority as a **realm role** (the
role list Keycloak emits under `realm_access.roles` via the default
roles scope) need not add the group and mapper above. Set
`JWT_PLATFORM_ADMIN_ROLE_NAME` (settings field
`Settings.jwt_platform_admin_role_name`) to the role's name and the
backplane grants `platform_admin` when **either** the boolean claim
says true **or** that exact role name appears in `realm_access.roles`.
The setting is **unset by default** — behaviour is then exactly the
boolean-claim path above, so no existing deployment changes. The match
is **exact string equality** (no prefix / substring: `meho-admin` never
matches `meho-admins`), and the source stays **fail-closed** — a
malformed `realm_access` shape (`realm_access` not an object, `roles`
not a list of strings) or an absent role resolves to `False`, and a
malformed shape is logged under `malformed_platform_admin_realm_access`.

> Status: the backplane primitive (the `platform_admin` field + claim
> extraction) landed under [#1638]. Both standard setups now make the
> group `MEHO-Platform-Admins` (attribute `platform_admin` = `true`) and
> a User Attribute mapper `platform-admin`, and put the first admin in
> the group: the built-in Keycloak since #4043, and
> `meho admin keycloak bootstrap-clients` since #5237.

## The retired groups `MEHO-SA-Operators` and `MEHO-Approvers`

A realm that an older MEHO version set up can still have these two groups
and an `approver` mapper. MEHO does not remove them from the realm.

- **The groups give no access.** A person whose tenant and role come from
  one of them is refused with `401 retired_role_group`, and the message
  names the group. In a login with several tenants, only the tenant of
  the retired group is lost.
- **Sub-groups.** A sub-group of a retired group counts too when the token
  shows it: with the `meho_tenants` list, or with **Full group path** on.
  A token with short group names and no list does not name the parent
  group, so move the members of sub-groups by hand.
- **Move each person** to one of the three role groups
  ([Step 3](#step-3--put-each-person-in-one-group)), and take them out of
  the old group. Then delete the empty group.
- **The `approver` mapper gives nothing.** MEHO does not read the
  `approver` claim. You can delete the mapper from each client.

`Operator.approver` stays in the code for roles that customers define
later. No login sets it today.

## Status

| Item | Side | State |
| --- | --- | --- |
| Recipe (this doc) | producer | landed in this PR ([`./keycloak-tenant-claims.md`](./keycloak-tenant-claims.md)) |
| Backplane reads `tenant_id` from JWT | producer | landed ([#222](https://github.com/evoila/meho/issues/222), T2 / T3) |
| `require_role(min_role)` enforces `tenant_role` | producer | landed ([#222](https://github.com/evoila/meho/issues/222), T4) |
| Per-tenant audit-row isolation test | producer | landed ([#222](https://github.com/evoila/meho/issues/222), T6) |
| Three role groups + User Attribute mappers | producer | `meho admin keycloak bootstrap-clients` creates them ([#4590](https://github.com/evoila/meho/issues/4590)); decision in [`../decisions/login-role-groups.md`](../decisions/login-role-groups.md) |
| End-to-end `meho status` returns 200 | consumer | [Check 3](#check-3--meho-status-succeeds-against-the-v02-backplane), per install |

## References

- Parent Initiative: [#222 — G0.1 Tenant model](https://github.com/evoila/meho/issues/222) — JWT `tenant_id` claim extraction, tenant table, audit_log scoping, role-enum RBAC primitive
- Parent Goal: [#221 — G0 Foundational substrate](https://github.com/evoila/meho/issues/221)
- Decision: [`../decisions/login-role-groups.md`](../decisions/login-role-groups.md) — the login groups ([#4590](https://github.com/evoila/meho/issues/4590))
- Sibling handshake: [`./targets-yaml.md`](./targets-yaml.md) — the `targets.yaml` entry for the MEHO backplane itself
- Backend codebase walkthrough: [`../codebase/backend.md`](../codebase/backend.md) — `Settings`, `verify_jwt`, `Operator` model
- Keycloak Server Admin Guide — [Protocol Mappers](https://www.keycloak.org/docs/latest/server_admin/index.html#protocol-mappers)
- Keycloak OIDC layers — [UserInfo endpoint](https://www.keycloak.org/securing-apps/oidc-layers)
