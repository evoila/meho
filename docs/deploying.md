<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright (c) 2026 evoila Group -->

# Deploying and upgrading MEHO

> **Operators: start on the published docs site.** The
> outsider-readable install path now lives at
> <https://evoila.github.io/meho/> — the
> [install trail](https://evoila.github.io/meho/latest/install/),
> [credential backends](https://evoila.github.io/meho/latest/install/credential-backends/),
> [Keycloak realm setup](https://evoila.github.io/meho/latest/install/keycloak-realm/),
> [TLS and ingress](https://evoila.github.io/meho/latest/install/tls-ingress/),
> and [upgrades](https://evoila.github.io/meho/latest/install/upgrades/)
> (#2671). This file remains the in-repo deep-dive those pages link
> back into: chart-internals cross-references, the version-specific
> upgrade-notes table, and contributor-facing detail. The Upgrades page
> on the docs site shows all upgrade rows. The table here gets the rows
> of a release when the release pull request writes them.

Operator-facing guide for installing MEHO from cold and upgrading an
existing release. It consolidates deploy/upgrade knowledge that was
previously split across the chart values, the acceptance contracts, and
several deep-dive docs. It **links into** those deep-dives rather than
restating them — when a section says "see X", X is the source of truth.

Everything here is grounded in the shipped chart at
[`../deploy/charts/meho/`](../deploy/charts/meho/) and the example values
under [`../deploy/values-examples/`](../deploy/values-examples/). The chart
ships a typed [`values.schema.json`](../deploy/charts/meho/values.schema.json)
contract: every operator-supplied field the backplane cannot start without
is blank by default and rejected at `helm install` / `helm upgrade` /
`helm template` time with the exact failing field path, so a misconfigured
release fails up-front instead of CrashLoopBackOff-ing at first request.

## Scope and audience

- **Local / dev deploy** (kind, ~5 min) is covered in the repository
  [`README.md`](../README.md#deploy) and
  [`../deploy/values-examples/values-kind.yaml`](../deploy/values-examples/values-kind.yaml).
  This guide covers **production-shaped** installs against an
  operator-managed cluster.
- MEHO is on-prem-first. By default the chart installs its own
  PostgreSQL, Keycloak and OpenBao (an open-source Vault):
  `corePostgres.enabled`, `coreKeycloak.enabled` and `coreVault.enabled`
  are `true`. A production-shaped install usually brings its own
  PostgreSQL, Vault **or** GCP Secret Manager, and Keycloak realm, and
  sets the matching keys to `false`. See
  [`codebase/devops.md`](codebase/devops.md) for the chart's internals and
  [`acceptance/install.md`](acceptance/install.md) for the cold-deploy
  acceptance contract.

## Deploy from cold — prerequisites checklist

Satisfy every row before the first `helm install`. The rows are for an
install that brings its own PostgreSQL, Keycloak and Vault (the
`core*.enabled` keys set to `false`). With the built-in parts, the
chart takes care of the pgvector, database Secret and Keycloak rows. Two of the original
cold-install foot-guns (migrate-hook ServiceAccount ordering, #2391; the
unresolvable-MCP-audience dark boot, #2394) are now handled **inside the
chart** and are noted below as "chart-handled" — no operator step remains,
but they explain failure modes you may still hit if you mis-set values.

| Prerequisite | Why | Verify |
|---|---|---|
| PostgreSQL reachable with the `vector` (pgvector) extension **already created** | The pre-install migration Job runs Alembic revision `0003`, which executes `CREATE EXTENSION IF NOT EXISTS vector`. Creating an extension needs **superuser**, so a cold install against a least-privilege app role fails with `permission denied to create extension "vector"`. The chart deliberately does **not** automate this (rejected — see [`decisions/pgvector-superuser-prerequisite.md`](decisions/pgvector-superuser-prerequisite.md)). Pre-create it once as a superuser, or via CNPG `spec.bootstrap.initdb.postInitApplicationSQL` (**not** `postInitSQL`, which runs against the `postgres` database rather than the application one). | `psql -d meho -c "SELECT extname FROM pg_extension WHERE extname='vector';"` (CNPG: `kubectl exec <cluster>-1 -n <ns> -c postgres -- psql -d meho -c "CREATE EXTENSION IF NOT EXISTS vector;"`) |
| DB-credentials Secret (`postgres.credentialsSecret`) holding an **asyncpg** DSN at key `url` | The Deployment env reads `DATABASE_URL` from this Secret's `url` key. It must be an async driver DSN: `postgresql+asyncpg://<user>:<pass>@<host>:<port>/<db>` (a bare `postgresql://` DSN drives the sync driver and fails at connect). Provisioned directly (GSM/no-Vault) or synced by ESO (Vault). See [`../deploy/values-examples/README.md`](../deploy/values-examples/README.md). | `kubectl get secret <name> -o jsonpath='{.data.url}' \| base64 -d` (expect a `postgresql+asyncpg://` prefix) |
| Keycloak realm with the backplane confidential client + the public `meho-cli` device-code client and audience mappers | The JWT validator expects `iss == keycloak.issuer` and `aud` containing `keycloak.audience` (default `meho-backplane`). `meho login` drives the RFC 8628 device-code grant against `config.keycloakCliClientId`. The realm-side recipe (clients, protocol mappers, client scopes) is the auth-onramp section of the values-examples README. | `curl -fsS "$KEYCLOAK_ISSUER/.well-known/openid-configuration" \| jq .issuer` (see [Auth onramp recipe](../deploy/values-examples/README.md#auth-onramp-recipe-cli--mcp)) |
| MCP audience resolvable — set `ingress.host`, or `config.backplaneUrl`, or `config.mcpResourceUri` | Every `/mcp` Bearer token must carry `aud == MCP_RESOURCE_URI`. The chart derives `BACKPLANE_URL`/`MCP_RESOURCE_URI` from the Ingress host by default. If none of the three resolves, the chart **fails at render time** (#2394) with a remediation naming all three knobs — it will not deploy a dark, silent `/mcp`. **Chart-handled**: a mis-set install fails `helm template`, not at runtime. | `helm template meho ./deploy/charts/meho -f values.yaml \| grep -A1 MCP_RESOURCE_URI` |
| Internal-CA trust bundle (when Vault/Keycloak/Postgres use internal-CA certs) | Python's default TLS context only trusts public CAs. Mount the CA bundle via `extraVolumes` + `extraVolumeMounts` and point **both** `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` at it via `extraEnv` — httpx, asyncpg and SQLAlchemy honour `SSL_CERT_FILE`, while hvac drives `requests`, which ignores it and reads `REQUESTS_CA_BUNDLE` / `CURL_CA_BUNDLE` instead. See the [Internal-CA trust bundle](../deploy/values-examples/README.md#internal-ca-trust-bundle-extravolumes--extraenv) section. Clusters using only public CAs need nothing here. | `kubectl exec deploy/meho -- python -c "import os;print(os.environ.get('SSL_CERT_FILE'), os.environ.get('REQUESTS_CA_BUNDLE'))"` |
| Pinned, immutable `image.tag` | Deploy discipline (Goal #11) forbids `:latest` and treats `:main` as a dev-only moving alias, never a deploy target. Use `sha-<git-sha>` from a green `main` run or a `vX.Y.Z` release tag. The schema rejects an empty tag. | `helm get values meho -o json \| jq -r '.image.tag'` (must be non-empty, not `latest`/`main`) |
| First-boot timing budget | First boot registers the full typed-op catalog and preloads the fastembed embedding model **before** the app binds `:8000`. The default model (`BAAI/bge-small-en-v1.5`) is baked into the image (offline, version-locked), so the default deploy needs no HuggingFace egress or PVC; a **custom** `config.retrievalEmbeddingModel` downloads at runtime into the opt-in `retrieval.modelCache` PVC. On an empty database every operation also gets its embedding: at the 1-CPU limit about 1 minute for the plain public image, and about 5 minutes for an overlay image with the VMware connector packages (#4102). The 5 minutes is an estimate: it was measured on v0.43.0, which had about as many operations; the overlay image itself was not timed. The `startupProbe` budget is `failureThreshold × periodSeconds = 90 × 10s = 900s`. | `kubectl rollout status deploy/meho --timeout=960s` |

**Chart-handled cold-install fixes (no operator step, listed for failure-mode context):**

- **Migrate-hook ordering (#2391)** — the pre-install migration Job and its
  ServiceAccount are ordered so the Job never deadlocks waiting for an SA
  that Helm has not created yet.
- **Unresolvable MCP audience (#2394)** — see the MCP-audience row above;
  the chart fails at render time rather than serving a dark `/mcp`.

### Rights the installer needs

The person who runs `helm install` needs the rights of a namespace admin
in one namespace, and nothing more:

- **The rights:** the built-in Kubernetes `admin` ClusterRole, bound with a
  RoleBinding in the MEHO namespace only. On OpenShift, a project admin has
  these rights.
- **Why that is enough:** the chart creates nothing outside its namespace —
  no ClusterRole, ClusterRoleBinding, CRD, Namespace, StorageClass or
  webhook. CI checks this on every chart change: it fails on any
  cluster-scoped object, and it installs the chart on kind as a namespace
  admin (#4099).
- **The namespace must exist first.** Creating a namespace is a cluster
  right, so the cluster admin creates it, and the installer leaves out
  `--create-namespace`.
- **Opt-in custom resources:** with `eso.enabled`, `serviceMonitor.enabled`
  or `prometheusRule.enabled`, the installer also needs rights on those
  resources. Check before the install, for example
  `kubectl auth can-i create externalsecrets -n <namespace>`.

### Install with no internet

A site with no internet copies MEHO's images into its own image registry.
Two settings then make every pod pull from there (#4100):

- **`global.imageRegistry`**: your registry, for example
  `harbor.example.com/meho`. It replaces the registry host of every image.
  The path, the tag and the digest stay. An image with no host is a Docker
  Hub image: `valkey/valkey` becomes `harbor.example.com/meho/valkey/valkey`,
  and `busybox` becomes `harbor.example.com/meho/library/busybox`.
- **`global.imagePullSecrets`**: the login for your registry. Every pod
  gets it, in the chart and in every subchart. The older `imagePullSecrets`
  setting still works, but reaches only the pods of the main chart.

The steps:

1. Get the chart. Its file `images.txt` lists every image of the chart
   except MEHO's own. Each line holds the image, pinned by digest, and its
   path in your registry, with a tag. The list also holds images you may
   not need, for example the built-in parts when you bring your own;
   copying them does no harm.

   ```bash
   helm pull oci://ghcr.io/evoila/meho-chart --version <version> --untar
   cat meho-chart/images.txt
   ```

2. Copy each image into your registry, and then the MEHO image of the
   version you install (`image.tag`). First log in once: `skopeo login`
   asks for the password and writes the login to a file, so the password
   is never on a command line. `--all` copies every CPU type.
   `--preserve-digests` keeps the digest, so the chart's `@sha256:`
   addresses still work, even though you copy to a tag. The tag is only a
   label in your registry; the pods pull by digest.

   ```bash
   skopeo login --authfile registry-auth.json -u <user> harbor.example.com
   while read -r source path; do
     skopeo copy --all --preserve-digests --dest-authfile registry-auth.json \
       "docker://$source" "docker://harbor.example.com/meho/$path"
   done < meho-chart/images.txt
   skopeo copy --all --preserve-digests --dest-authfile registry-auth.json \
     docker://ghcr.io/evoila/meho:<image tag> docker://harbor.example.com/meho/evoila/meho:<image tag>
   ```

3. Create the pull secret from the same login file, and install. If the
   pods should use a login that may only pull, log in with that one into a
   second file and use that file here.

   ```bash
   kubectl create secret generic registry-login -n <namespace> \
     --type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson=registry-auth.json
   helm install meho oci://ghcr.io/evoila/meho-chart --version <version> -n <namespace> -f values.yaml \
     --set global.imageRegistry=harbor.example.com/meho \
     --set 'global.imagePullSecrets[0].name=registry-login'
   ```

4. Check that no pod waits for an image, and that every pod asks for an
   image from your registry. Read the images from the pod spec: the status
   can show an image id (`sha256:…`) or another name the node knows for the
   same image.

   ```bash
   kubectl get pods -n <namespace>     # no ErrImagePull or ImagePullBackOff
   kubectl get pods -n <namespace> \
     -o jsonpath='{.items[*].spec.containers[*].image} {.items[*].spec.initContainers[*].image}' \
     | tr ' ' '\n' | sort -u
   ```

## Install paths

Two credential-backend shapes are supported. Both use the same chart; they
differ only in `config.credentialBackend` and the credential-store block
the schema then requires. For a test cluster, the chart can also bring
its own PostgreSQL, Keycloak and Vault: see
[A throwaway install with the built-in parts](#a-throwaway-install-with-the-built-in-parts). The recommended flow substitutes an example
values file rather than long `--set` strings (the `--set` form is in
[`codebase/devops.md`](codebase/devops.md#install--upgrade)).

### Vault-backed (default)

`config.credentialBackend: vault` (the default) keeps every install on
today's Vault KV-v2 read: a schemeless `targets/<id>` ref and an explicit
`vault:targets/<id>` ref both dispatch to Vault, and the
`/api/v1/health` federation proof reads `secret/meho/test/federation`. The
schema requires `vault.address` (and the Keycloak/Postgres/NetworkPolicy
fields) for this backend. Full worked example:
[`../deploy/values-examples/values-example-lab.yaml`](../deploy/values-examples/values-example-lab.yaml).

```bash
helm upgrade --install meho ./deploy/charts/meho/ \
  --namespace meho --create-namespace \
  --set image.tag=sha-<git-sha> \
  -f values-site.yaml
```

### GSM / Vault-free

`config.credentialBackend: gsm` selects the GCP Secret Manager backend:
schemeless refs resolve through Secret Manager and the health proof reads
`gsm:<gsmProject>/meho-test-federation`. `vault.address` / `config.vaultAddr`
are left **blank** — the schema requires them only when the backend is
`vault`, and instead requires `gsm.enabled: true` + `gsm.project` here
(`vault.address` became optional on the gsm backend in #2277). MEHO runs
under a GKE Workload Identity SA (no SA JSON keys);
`config.gsmImpersonateSa` optionally impersonates a dedicated reader SA.
The Vault tenant-scope guard does not apply to the GSM backend, so a
gsm `secret_ref` needs no `VAULT_KV_TENANT_SCOPE_PREFIX=""` `extraEnv`
workaround (contrast the Vault path in the
[version-specific notes](#version-specific-upgrade-notes) below — #2585).
Instead, list the Google Cloud projects MEHO may read secrets from in
`GSM_PARAM_ALLOWED_PROJECTS` (comma-separated project ids, through
`extraEnv`): a target's `gsm:` login and a `gsm:` ref in an operation
parameter are read only from a listed project. The list is empty by
default, so without it every `gsm:` target is refused at registration and
every stored one fails dispatch with
`connector_error: GcpSecretManagerReadError`. The readiness probe's own
secret (`gsm:<gsmProject>/meho-test-federation`) is not on this rule.
Full worked example:
[`../deploy/values-examples/values-gsm-example.yaml`](../deploy/values-examples/values-gsm-example.yaml).

```bash
helm upgrade --install meho ./deploy/charts/meho/ \
  --namespace meho --create-namespace \
  --set image.tag=sha-<git-sha> \
  -f values-gsm.yaml
```

#### Per-operator WIF and background dispatch (#2642)

`gsm.workloadIdentityFederation.audience` switches credential reads onto
the **calling operator's** identity: MEHO exchanges their Keycloak JWT at
`sts.googleapis.com`, so GCP's own audit log names the operator rather than
MEHO's platform SA. Leaving it empty keeps the SA-direct read above. These
keys render into the ConfigMap as `GSM_WIF_*` — no `extraEnv` needed. A
copy-pasteable worked example (WIF keys populated, `checkRunner` enabled for
the on-prem shape, zero `extraEnv`) lives at
[`../deploy/values-examples/values-gsm-wif-example.yaml`](../deploy/values-examples/values-gsm-wif-example.yaml).

Turning that on raises a question the interactive path doesn't have:
**background dispatch has no calling operator.** Sensor evaluations
(Initiative #2416) run on a timer with no bearer token, so there is nothing
to federate. Decide which identity serves them:

| Deployment | Ambient GCP identity | Background reads run as | Extra config |
|---|---|---|---|
| WIF unconfigured (Phase 1) | required | MEHO's Workload Identity SA | none |
| GKE + per-operator WIF | yes (Workload Identity) | MEHO's Workload Identity SA (`auth_path=sa_direct_fallback`) | none |
| On-prem / no pod identity + per-operator WIF | no | the check-runner principal, federated through WIF | `checkRunner.*` |
| On-prem / no pod identity + per-operator WIF, no `checkRunner` | no | **nothing — credentialed Sensors read `unknown` forever** | — |

**"Background reads" here means the empty-`raw_jwt` callers only** — the
sensor check-runner, the topology-refresh scheduler, the legacy connector `execute()` shims. It does **not** cover
connector `probe()` / `fingerprint()`. Those build their operator with
`synthesise_system_operator()`, which by deliberate design (G3.10) carries a
**non-empty placeholder** `raw_jwt`; `_select_auth_path` only tests
truthiness, so on a per-operator-WIF install a probe takes the `wif` path
and federates that placeholder at `sts.googleapis.com`, which rejects it.
Row 2 does **not** rescue credentialed-target probes on a per-operator-WIF
install — they fail with `GcpSecretManagerReadError` and `auth_path=wif`,
on GKE as much as on-prem. The failed exchange is otherwise harmless: the
placeholder is a fixed non-secret sentinel, not a credential, and the
connector degrades to `reachable=false` / `auth_failed` rather than raising.
Making probes take the fallback would mean teaching `_select_auth_path` to
treat the placeholder as absent, which is a behaviour change with its own
blast radius and is tracked separately — this release documents the
behaviour rather than changing it.

The last row is the failure the third one exists to prevent. Configure it:

```yaml
checkRunner:
  enabled: true
  clientId: meho-check-runner # confidential Keycloak client
  clientSecret:
    secretName: meho-check-runner # Secret you provision; wired via secretKeyRef
    secretKey: client_secret
```

Realm side, create a confidential client with the `client_credentials`
grant enabled and an audience mapper matching the WIF provider's allowed
audience (same shape as the agent/runner principal clients —
[`cross-repo/keycloak-agent-client.md`](cross-repo/keycloak-agent-client.md)),
and grant the federated principal `roles/secretmanager.secretAccessor` on the
target secrets. Leaving `checkRunner.enabled: false` is safe on any
deployment that does not use per-operator WIF, and changes nothing for
targets whose credentials MEHO does not have to fetch per read.

#### `checkRunner.*` on a Vault deploy widens what background dispatch can read

`checkRunner.*` is not a GSM-only knob, and on `credentialBackend: vault` it
is **not** inert-until-you-provision-more. The `meho-mcp` JWT role this
project documents
([`cross-repo/vault-provisioning.md`](cross-repo/vault-provisioning.md#2-role-meho-mcp))
is bound to the backplane audience (`bound_audiences=<keycloak-audience>`)
and to MEHO's addresses (`token_bound_cidrs`), with **no** `bound_subject`
and **no** `bound_claims`. Its policy is the per-tenant policy of surface 3
in the same guide: each login reads the secrets of the tenant its Vault entity belongs to.
The runner mints its token with `audience=KEYCLOAK_AUDIENCE` from the same
MEHO pods, and the realm recipe just above tells you to add the matching
audience mapper. So Vault would accept the runner principal against the
existing role. MEHO does not use the existing role for the runner: on a
Vault install the check runner does not start unless
`VAULT_CHECK_RUNNER_ROLE` names a role of its own, other than
`VAULT_OIDC_ROLE`. Without one it logs `sensor_runner_refused` and
evaluates no Sensor.

Concretely, enabling `checkRunner.*` on a Vault install removes the
"system-initiated calls cannot perform an operator-context Vault read"
carve-out that the rest of this credential layer is built on — every
scheduled evaluation can then read the target credentials that the
runner's own role grants. That may be exactly what you want (it is what
makes credentialed Sensors work on Vault), but it is a deliberate choice
about what MEHO may read, not a no-op.

Give the runner its own role:

- **Required** — give the runner client a **distinct** audience *instead
  of* the backplane audience mapper (Keycloak audience mappers add to `aud`
  rather than replace it, so a client carrying both still passes
  `meho-mcp`'s `bound_audiences`), provision it a **separate**, narrower
  Vault JWT role whose policy covers only the secrets your Sensors evaluate,
  and point the backplane at that role with `VAULT_CHECK_RUNNER_ROLE` (#2757)
  so only background dispatch uses it while interactive logins keep
  `VAULT_OIDC_ROLE`. The inbound event intake reads event source secrets
  with the same token and role, so the role's policy must also cover
  `secret/data/tenants/+/event-sources/*` (the recipe lists the paths).
- **Extra step** (the runner still needs its own role, as above) — add an
  **exact-match** `bound_claims` to `meho-mcp` keyed
  on a claim value only operator tokens carry, e.g. a dedicated
  `meho-operator` realm role. A `bound_claims_type=glob` `"*"` is not a
  restriction: it matches any present value, and the runner's
  `client_credentials` token carries `preferred_username =
  service-account-<clientId>` like any other principal.

Both recipes, plus the `vault write auth/jwt/login` command that proves
which one is in force, are in
[`cross-repo/vault-provisioning.md` § "Bounding the check-runner principal"](cross-repo/vault-provisioning.md#7-bounding-the-check-runner-principal-2642).
The chart prints the same warning in its `helm install` notes whenever
`checkRunner.enabled: true` meets `config.credentialBackend: vault`.

On a Vault install the backplane requires this recipe: with a
runner principal and `VAULT_ADDR` set, the check runner does not start
unless `VAULT_CHECK_RUNNER_ROLE` names a role of its own (not
`VAULT_OIDC_ROLE`). Set it through `extraEnv`, or turn
`checkRunner.enabled` off.

Diagnostics: the `gsm_secret_accessed` structlog event carries an
`auth_path` of `wif`, `sa_direct`, or `sa_direct_fallback`, so you can see
which identity served a given read. A read that could not resolve any
identity fails with `connector_error: GcpSecretManagerReadError` — never a
Vault-named error on a Vault-free deploy (#2642).

### A throwaway install with the built-in parts

Use this for a test cluster, for example [kind](https://kind.sigs.k8s.io/),
when you need a real login, a real policy check and a real Vault. The chart
brings its own PostgreSQL, Keycloak and OpenBao (an open-source Vault), so
you need nothing outside the cluster. The kind example file
(`values-kind.yaml`) is not enough for this: it runs with mocks only.

1. **Install an ingress controller** in the cluster. kind has none; see
   kind's Ingress guide.
2. **Write a values file.** Start from
   [`../deploy/linux-server/values-single-node.yaml`](../deploy/linux-server/values-single-node.yaml),
   the values of the single-server install. It turns on `corePostgres`,
   `coreKeycloak` and `coreVault`. Add the answers of your cluster:

   ```yaml
   image:
     tag: <release tag>                # or your own image; see below
   ingress:
     className: nginx                  # your ingress controller's class
     host: meho.example.com            # a name your browser reaches
   networkPolicy:
     ingressControllerNamespace: ingress-nginx
     postgresCIDR: 10.244.0.0/16       # the pod range; kind's default
     vaultCIDR: 10.244.0.0/16
   coreKeycloak:
     hostname: meho.example.com        # the same as ingress.host
     firstTenantId: <a new UUID>
     ci:                               # optional: a login for scripts
       enabled: true
       tenantId: <another new UUID>
   ```

   To test your own image, put its `image` block here in place of the
   release tag: `repository`, `tag`, an empty `digest` and
   `pullPolicy: Never`, as in
   [`codebase/connector-packages.md`, "Try your image on a local kind cluster"](codebase/connector-packages.md#try-your-image-on-a-local-kind-cluster).
   Do not pass a tag on the `helm` command line (`--set image.tag=...`):
   it wins over the file and asks for an image the cluster does not have.

3. **Set nothing for the database or Vault.** The chart points MEHO at
   the built-in PostgreSQL and OpenBao itself (#4047). Leave
   `postgres.credentialsSecret`, `vault.address` and `config.vaultAddr`
   unset: the render stops if they name anything else.
4. **Install and wait:**

   ```bash
   helm upgrade --install meho ./deploy/charts/meho/ \
     --namespace meho --create-namespace --wait --wait-for-jobs --timeout 15m \
     -f deploy/linux-server/values-single-node.yaml -f my-values.yaml
   ```

   Keep `--wait`: without it, Helm says `deployed` while a pod still fails.
5. **Trust the certificate.** The install makes a certificate for
   `ingress.host`, signed by a small CA it makes at the same time
   ([`codebase/core-secrets.md`](codebase/core-secrets.md)). Your
   workstation does not know this CA. So `meho login` stops with a
   certificate error before it prints the address and the code, and the browser warns.
   Save the CA certificate from the TLS Secret and trust it:

   ```bash
   kubectl -n meho get secret meho-core-tls -o jsonpath='{.data.ca\.crt}' \
     | base64 -d > meho-ca.crt
   ```

   - `meho login` and the browsers Chrome, Edge and Safari use the trust
     store of the operating system. Add the file to it. On macOS:
     `security add-trusted-cert -k ~/Library/Keychains/login.keychain-db meho-ca.crt`.
     On Ubuntu and Debian: copy it to
     `/usr/local/share/ca-certificates/meho-ca.crt` and run
     `sudo update-ca-certificates`. On Windows, as administrator:
     `certutil -addstore Root meho-ca.crt`.
   - Firefox on Windows and macOS reads the system store too. On Linux it
     has its own store: import the file under Settings, Privacy & Security,
     Certificates.
   - The Claude Code plugin and the Claude Desktop bundle take the file
     through `MEHO_CA_CERT` or their CA bundle field. See
     [`cross-repo/mcp-client-setup.md`](cross-repo/mcp-client-setup.md).

   A new install, or a change of `ingress.host`, makes a new CA. Then trust
   the new file and remove the old one.
6. **Log in.** The install makes two people with temporary passwords. The
   first login needs a browser: Keycloak asks for a new password, a name
   and an email. See [`codebase/core-bootstrap.md`](codebase/core-bootstrap.md).
   Give the people an email on a normal domain, such as `example.com`.
   Today MEHO refuses a person whose email ends in `.local` or `.test`
   (#5561).

The CI login (`coreKeycloak.ci`) is a machine login. It cannot register an
agent or create a grant; both answer 403 `human_principal_required`. A
proof that uses an agent also needs a person's login. See
[`codebase/core-bootstrap.md`, "The CI login"](codebase/core-bootstrap.md#the-ci-login-off-by-default).

To test your own image on kind (`kind load docker-image` and
`image.pullPolicy: Never`), see
[`codebase/connector-packages.md`](codebase/connector-packages.md#try-your-image-on-a-local-kind-cluster).

Throw the cluster away after the test. With `coreKeycloak.ci` on, the
install has a login with fixed admin rights, so never use it for real
work.

### Operator console (`/ui/*`) — optional, either backend

The browser console is off by default and all-or-nothing. To light it up,
set `config.uiKeycloakClientId` (the public `client_id` of a confidential
`meho-web` Keycloak client, rendered as `UI_KEYCLOAK_CLIENT_ID`) **and**
`uiConsole.enabled: true` with `uiConsole.secretName` pointing at a Secret
that holds both the web client secret and a Fernet session-encryption key
(#2594). The schema then requires all three, so a half-configured console
fails at `helm install` rather than returning `503 ui_oauth_not_configured`
at first login. Realm-side recipe:
[Operator-console OAuth wiring](../deploy/values-examples/README.md#operator-console-browser-bff-oauth-wiring-2594).

### Approval custody key — required for credential-write approvals

Since v0.35.2, a credential-write operation (for example a Vault KV write)
can only wait for approval when the backplane has a valid
`APPROVAL_HANDOFF_ENCRYPTION_KEY`. MEHO stores the operation's input
encrypted with this key while it waits. **Without the key, MEHO denies every
such operation** — for human and service callers alike. A credential-write
that runs at once under a standing grant does not need the key.

With a built-in core part (`corePostgres`, `coreKeycloak` or `coreVault`
on), the install makes the key itself in the Secret
`<release>-core-approval-handoff` and keeps it on upgrades; there is no
step. Without a built-in part, `approvalHandoff` is off by default, because
the key must come from a Secret you create. Then this step is **required**
on any deployment that uses credential-write operations:

1. Create a Fernet key:
   `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
2. Store it in a Kubernetes Secret (or sync it from your secret manager).
3. Set `approvalHandoff.enabled: true` and `approvalHandoff.secretName` to
   that Secret, then run `helm upgrade`.

Check it with `GET /ready`: `features.approval_custody.custody` reads
`configured`, `missing` or `malformed`. With `metricsAuth.enabled` on (the
default), `/ready` shows this only to a caller that sends the metrics token;
the command is in the part "The approval hand-off key" of the install guide. `helm install` and `helm upgrade`
also print a warning while the block is off. Full steps, the pipe-in Secret
command and key rotation:
[Credential-write execution custody](codebase/approvals.md#required-set-the-custody-key-3712).

## Upgrading

### What a `helm upgrade` does mechanically

1. The database migration (`python -m meho_backplane.db.migrate` →
   `alembic upgrade head`) runs in one of two places. The runner exits
   non-zero on any Alembic failure.
   - **Bring-your-own PostgreSQL** (`corePostgres.enabled: false`): a
     Helm hook Job (`helm.sh/hook: pre-install,pre-upgrade`,
     `hook-weight: "-10"`) runs it **before** the new Deployment is
     created or rolled forward. A failure fails the release. A failed Job
     stays for 10 minutes (`ttlSecondsAfterFinished: 600`), so you can
     read it with `kubectl logs`.
   - **Built-in PostgreSQL** (`corePostgres.enabled: true`, #5248): the
     chart renders no hook Job. Each new MEHO pod runs the migration
     first, in its init container `migrate` (a container that must finish
     before the main container starts). It waits for the database
     (`MIGRATION_DB_WAIT_SECONDS`, default 300 seconds) and holds a
     database lock, so a second pod waits and then changes nothing. Read
     its log with `kubectl logs <pod> -c migrate`.

   See
   [`codebase/devops.md`](codebase/devops.md#migration-job-templatesmigration-jobyaml).
2. A pod without the migration never takes traffic.
   - With the hook Job, the new Deployment rolls only after the migration
     succeeds.
   - With the built-in PostgreSQL, a failed migration keeps the new pod
     out of Ready. The old pod has already stopped (step 4), so MEHO is
     down until you run `helm rollback`. Helm sees this failure only with
     `--wait`. Without it, Helm reports success and only the pod status
     shows the failure. So run `helm upgrade` with `--wait`.
3. The new version ends the approval requests that still wait (#5030). A
   person approves one exact release, so at start-up every `pending`
   request from an older release expires with the reason
   `release_changed`, and an approved request from an older release that
   has not run is refused before any vendor call. The requester asks
   again. See
   [`codebase/approvals.md`](codebase/approvals.md#an-approval-covers-one-exact-release-5030).
4. The old pod stops before the new pod starts (#5024). The chart's
   update strategy is `Recreate` (`updateStrategy`), so two releases never
   work on the database at the same time. The old pod first keeps serving
   for 5 seconds (`shutdown.preStopSleepSeconds`), so the Service and the
   ingress stop sending it requests. Then it takes no new calls and lets
   running operations finish, for up to 60 seconds
   (`shutdown.drainSeconds`). An operation that still runs then is
   recorded as unfinished: a log line `operation_unfinished_at_shutdown`
   and an audit row with `result_status: unfinished`. Check its target
   before you run it again. An update therefore costs about one to two
   minutes without MEHO: the drain, plus the start of the new pod. Plan
   updates for a quiet time. Details:
   [`codebase/shutdown-drain.md`](codebase/shutdown-drain.md).

### Helm 4 / server-side-apply field-conflict caveat

MEHO is deployed with **Helm 4**, which performs upgrades via Kubernetes
**server-side apply** (`--server-side auto`). SSA tracks per-field
ownership by *field manager*. When a release first ships a field that
operators commonly hand-patched onto the running Deployment during an
earlier version — the live example is v0.22.0 introducing the backplane
`startupProbe` for the first time (#2393; absent in `v0.21.0`, present in
`v0.22.0`) — the chart's apply **conflicts** with the field manager that
owns that field, e.g. `Apply failed with 1 conflict: conflict with
"kubectl-patch"` (or `"kubectl-edit"`).

**Pre-flight check** — before upgrading, look for foreign field managers on
the Deployment:

```bash
kubectl get deploy meho -n meho -o yaml --show-managed-fields \
  | grep -E 'manager:|f:startupProbe'
```

Any `manager:` other than `helm` / `helm-controller` owning a field the
new chart sets will conflict.

**Remedy** — force the chart to take those fields:

```bash
helm upgrade meho ./deploy/charts/meho/ --force-conflicts -f values.yaml
```

`--force-conflicts` makes server-side apply overwrite conflicting fields
and hand ownership to Helm. Note (observed in the field): `--take-ownership`
is **not** the right flag here — it ignores Helm's ownership *annotation*
check and adopts whole un-owned *resources*, not individual SSA *fields*,
so it does not clear a per-field conflict.

### Upgrade from a chart without a strategy (#5962)

An install made with a chart before v0.46.0 has `RollingUpdate` and a
`rollingUpdate` block on its live Deployment (Kubernetes filled them in).
Helm 4 server-side apply does not remove that block, and Kubernetes refuses
it together with `Recreate` (`spec.strategy.rollingUpdate: Forbidden`). The
chart therefore runs a `pre-upgrade` Job that removes the block and sets
`Recreate` first. It renders only when `lookup` finds the block, so Argo CD
(which renders with `helm template`) never runs it. Recovery for a revision
that already failed, and for Argo CD:
[Upgrades](../docs-site/install/upgrades.md#upgrade-fails-with-specstrategyrollingupdate-forbidden).
Details: [`codebase/devops.md`](codebase/devops.md#update-strategy-and-pod-stop-5024).

### Rollback

`helm rollback meho` is supported, but **migrations are forward-only**: the
migration hook has no pre-rollback `alembic downgrade`, so the schema stays
at `N+1` after a rollback to an app version that expects `N`. The chart
relies on backend forward-compat (an `N` app tolerating an `N+1` schema).
See the [`helm rollback meho` acceptance contract](acceptance/rollback.md)
for what "verified" means and the schema-check fallback. When a new
release fails to start, the old pod has already stopped (step 4 above), so
MEHO is down until you roll back; the contract lists the recovery steps.

## Version-specific upgrade notes

Add a row in the same PR that carries an upgrade-relevant change (this
discipline is enforced by a checklist line in
[`RELEASING.md`](RELEASING.md)). Do not edit this table: add the row as its
own file in [`upgrade-rows/`](upgrade-rows/README.md), so two pull requests
never conflict here. Rows of the next release are on the
[Upgrades page](https://evoila.github.io/meho/latest/install/upgrades/)
until the release adds them here
(`python3 scripts/ci/upgrade_rows.py --write`).

| Version | Upgrade note | Action |
|---|---|---|
| **v0.15.0** | The Vault KV tenant-scope guard became **default-on** (#1725). The mount-pinned default namespace is `secret/tenants/{tenant_id}/`. | Run the `secret_ref` migration runbook, **or** hold with `VAULT_KV_TENANT_SCOPE_PREFIX=""` (as an `extraEnv` entry) until migrated. See [`codebase/connectors-vault-tenant-scope.md`](codebase/connectors-vault-tenant-scope.md). GSM-backend installs are unaffected (the guard is Vault-only, #2585). |
| **v0.22.0** | First release to ship the backplane `startupProbe` (#2393). | On a cluster where you previously hand-patched a `startupProbe`, the Helm 4 SSA upgrade conflicts with `kubectl-patch`/`kubectl-edit`. Pre-flight `--show-managed-fields`, remedy `helm upgrade --force-conflicts` (see [Upgrading](#upgrading)). |
| **v0.31.0** | The MCP tool surface is claim-scoped (#3154): a default session lists and dispatches only the 25-tool working surface; the 53 operator-plane tools require the `mcp:admin` OAuth scope, and the three approval-decision verbs (`meho_approvals_approve`/`_reject`, `meho_agents_grant_elevate`) have no MCP path at all (#3155). | Agent sessions that used operator-plane tools break until they request elevation: add `mcp:admin` as an **optional** (request-only) client scope on the MCP client in your realm, then opt sessions in via `MEHO_MCP_SCOPES=mcp:admin` (Claude Code plugin) or the `.mcpb` `scopes` user_config — see [`codebase/mcp.md`](codebase/mcp.md). Approval decisions move to the operator console / CLI. Migrations `0077` (tenant announce-gate flag) and `0078` (`service_principal_grant` table, #3151) are both additive-only; no schema action. |
| **v0.32.0** | A new most-restrictive `destructive` `safety_level` tier lands (`safe < caution < dangerous < destructive`, #3196), excluded by default at every gate — non-grantable to agents (`deny` ceiling), parked for service principals, and never minted to a satellite — reachable only through the governed-delete approval flow (preview-hash-bound `call_operation` + mandatory blast-radius, #3197). Several delete/remove ops adopt it: `vmware.composite.vm.destroy` (#3198), `bind9.record.delete` (#3231), pfSense NAT-rule + alias delete (#3232), `bind9.record.remove` **promoted** from a lower tier (#3247), plus three further caution-tier permanent-removal ops (#3288). | Automation, agents, or service principals that previously called these ops directly are now refused (dispatch is non-grantable); a human must approve each governed delete via the console/CLI approvals plane (`meho_approvals_approve`/`_reject` are human-only). No config change is needed to adopt the safer default. Migrations `0079`–`0096` are additive-only (`0084` widens the `ck_endpoint_descriptor_safety_level` CHECK constraint for the new tier); no manual schema step. See [`docs/decisions/governed-delete-operations.md`](decisions/governed-delete-operations.md). |
| **v0.33.5** | First release since v0.32.0 to carry schema migrations — the alembic head advances **`0097` → `0099`**. `0098` (#3419) adds two nullable `service_principal_grant` columns (`target_product`, `target_name_pattern`) for standing-grant **target selectors** and narrows the targetless partial unique index to *pure* targetless grants; `0099` (#3420) adds the nullable `approval_request.resume_parent` column for composite sub-op approve-resume. | Both migrations are additive-only; no manual schema step — the `pre-install,pre-upgrade` migration Job runs `alembic upgrade head`. The additive-only `upgrade()` bodies keep a `helm rollback` across this upgrade readiness-safe (an older image reads the newer schema, `db_ahead=true`). |
| **v0.34.0** | SSH connectors check the host key of every target (#3467). A target whose Vault secret has no `known_hosts` entry and no `known_hosts_insecure` setting is refused before the connection opens, with `SshHostKeyUnpinnedError`. This hits every connector that uses SSH (linux, bind9, pfSense, rke2 and others). | **Before you upgrade from an older release**, add a `known_hosts` entry to the Vault secret of every SSH target. Get the line with the safe `net.ssh_keyscan` operation and check its SHA256 fingerprint another way before you trust it. Or set `known_hosts_insecure: true` in the secret. Then MEHO does not check the host key, and it writes a warning to its log on each new connection. To find the targets to fix, run `scripts/acceptance/ssh-host-key-pins.sh` against the release you run now (see step 6 of [`RELEASING.md`](RELEASING.md#6-deploy--smoke)). It lists every SSH target and ends with exit code 1 when one has neither setting. Without one of the two, every SSH operation on that target fails after the upgrade. This includes the SSH reads that build the preview before a destructive change. |
| **v0.35.0** | The vSphere 9.0 ingested `vmware-rest` catalog is now guarded against unqualified targets (#3565): an enabled 9.0 ingested descriptor dispatched against a non-`vmware` target or one whose version falls outside `>=9,<10` (missing, invalid, or **8.0.x**) is refused **before policy/approval** with the structured error `unqualified_target_version` and one synchronous audit row. The release also registers `vmware-rest-8.0` (#3569), but the bundled `vmware/8.0` catalog (`meho connector ingest --catalog vmware/8.0`) is a **minimal placeholder** — inventory reads only, no hardware writes or content-library ops. No schema migrations in this release (alembic head stays `0101`). | For fingerprinted **8.0.x** targets, ingest an 8.x catalog for `vmware-rest-8.0`. For full coverage, ingest the vendor vSphere 8.0 U3 OpenAPI documents — `meho connector ingest --product vmware --version 8.0 --impl vmware-rest --spec <vcenter.yaml> [--spec <vi-json.yaml>]` — then `meho connector review vmware-rest-8.0` and `meho connector enable vmware-rest-8.0 --confirm`. **Callers that pin `connector_id=vmware-rest-9.0` for 8.0.x targets must switch to `vmware-rest-8.0`** (see #3600). 9.x targets and typed/composite ops are unaffected; no config or schema action is required for the guard itself. |
| **v0.35.1** | Enabling **read** operations on a built-in (global) connector now requires `platform_admin`; a plain `tenant_admin` mutating any built-in connector row (enable / disable / enable-reads / edit-op / edit-group, across REST, MCP and the console) is refused with the structured error `builtin_connector_write_forbidden` (`403`, was a misleading `404`, #3646). No schema migrations in this release (alembic head stays `0101`). | Operators who relied on `tenant_admin` to bulk-enable reads on built-in connectors must grant `platform_admin` — via the boolean `platform_admin` claim or the new realm-role setting `jwt_platform_admin_role_name` / `JWT_PLATFORM_ADMIN_ROLE_NAME` (#3651), which reaches the pod through the chart's `extraEnv`. Tenant-scoped connector rows are unaffected; no config or schema action is required otherwise. |
| **v0.35.2** | First release since v0.33.5 to carry a schema migration — the alembic head advances **`0101` → `0102`** (#3664): `0102` adds the nullable `approval_request.execution_handle` column and a new `approval_execution_payload` table for the encrypted one-time credential-write hand-off. Operator-visible behaviour also changes in three places: `connector enable` now also enables a connector's **ungrouped** descriptors (`group_id IS NULL`) and a `disable` → `enable` cycle sweeps previously stranded ungrouped write/typed ops (#3691); a re-ingest whose LLM grouping pass fails **after** the register/upsert has committed now ends `degraded` with `error_class="grouping_failed_after_register"` (register counts preserved) instead of a bare `failed` (#3690); and the flight recorder now structurally redacts OVF property values in captured deploy request/response bodies (#3698). | The migration is additive-only; no manual schema step — the `pre-install,pre-upgrade` migration Job runs `alembic upgrade head`, and the nullable column plus the unused new table keep a `helm rollback` across this upgrade readiness-safe (an older image tolerates the newer schema, `db_ahead=true`). **REQUIRED (#3712):** configure `APPROVAL_HANDOFF_ENCRYPTION_KEY` via the Helm `approvalHandoff` Secret reference (#3664) before you roll this release on any deployment where a credential-write operation may wait for approval. The chart leaves `approvalHandoff` off by default, and with no key MEHO **denies** every such operation instead of letting it wait. Steps (create the key, store it in a Secret, set the values) are in [Approval custody key](#approval-custody-key--required-for-credential-write-approvals). Approvals already waiting before the upgrade are not backfilled and still run. Operators who ran an earlier full `connector enable` can re-run it (or `disable` then `enable`) to pick up ungrouped ops left at default-deny. Recorder redaction is forward-only: deploy-body traces captured before this release retain their plaintext OVF property values until they age out of the 30-day trace store. |
| **v0.35.3** | `vmware.composite.vm.guest.file.read` moves from `safe` to `caution` (#3720): agent and service principals now **park for approval** on every call (a standing grant cannot lift it), while human seats execute as before. The same composite gains an opt-in `fetch_content=true` mode that fetches the transfer ticket server-side with a streamed size cap (1 MiB default, 8 MiB max) and returns the content behind a result handle; `fetch_content=false` is unchanged. Separately, the flight recorder now classifies every login-bearing vSphere guest composite (guest process list, environment read, file read) as `credential_write`, so their captured request bodies — which can carry the in-guest login password — are never recorded (#3718). No schema migrations in this release (alembic head stays `0102`, unchanged since v0.35.2, #3664). | Agent and service callers of `vmware.composite.vm.guest.file.read` begin parking on upgrade; a human approves each call via the console/CLI approvals plane, or a human seat calls it directly. The recorder classification is forward-only: guest-composite traces captured before this release retain their recorded request bodies until they age out of the 30-day trace store. No config or schema action is required. |
| **v0.35.4** | `vmware.object.collect` responses gain two additive keys per object — `missing_properties` (each `missingSet` entry's property path plus, when the collector returned a per-property fault, its concrete vim fault type name) and `missing_fault_summary` (a `{fault_type: count}` roll-up); names and counts only, never fault text (#3772). `vmware.composite.vm.guest.file.read` server-side transfer errors now carry response **metadata only** — the HTTP status, the allow-listed `Content-Type` token, and the declared `Content-Length` — with no response body read or echoed (#3768). Stored result records cap their entire encoded envelope at the configured **16 MiB** default, keeping the longest whole-row prefix that fits and marking `storage_coverage` complete or partial (#3722). The CLI gains `meho service-principal grants` commands and the console a unified grants view for operator visibility and tenant-admin grant management (#3533 / #3774). | No schema migrations in this release (alembic head stays `0102`). The `object.collect` additions are additive and optional — historically-captured or older-connector responses still validate — so callers are unaffected. No config action is required. |
| **v0.35.5** | Standalone-ESXi reads now self-heal an expired SOAP session with exactly one re-login (#3773): when `vmware.object.collect` resolves an object but **every** requested property returns in `missingSet` under an auth-class fault, the connector invalidates the cached session and re-reads once. A new env var `VMWARE_SOAP_SESSION_MAX_AGE_SECONDS` (default **1200 s** / 20 min; `0` disables; unset / invalid / negative fall back to the default) proactively re-establishes a warm session before the host's 30-minute idle timeout, and reaches the pod through the chart's `extraEnv` if an operator wants to change it. Probe `reachable` now reflects an authenticated liveness read, so a host whose SOAP session cannot be re-established shows **unreachable** instead of reachable-from-cache (#3710). | No schema migrations in this release (alembic head stays `0102`). No config action required. |
| **v0.35.6** | `vmware.composite.host.datastore_mount_nfs` is now idempotent (#3784): before issuing `CreateNasDatastore` the composite reads the host's mounted NAS datastores and matches on the export identity `(remoteHost, remotePath)` (case-insensitive host, trailing-slash-insensitive path). An already-mounted export returns `status="already_mounted"` with the existing datastore moid and writes nothing; the requested name held by a *different* export returns a structured `status="name_conflict"` refusal; and a concurrent-mount `DuplicateName`/`AlreadyExists` race is recovered by re-reading rather than surfacing the raw vim fault. Previously each of these surfaced the host fault as `connector_error`, so an automation pack re-running the mount step could never converge once the datastore was mounted. A fresh mount and every non-duplicate fault are unchanged. | No schema migrations in this release (alembic head stays `0102`). No config action required. |
| **v0.35.7** | Two new governed vSphere composites land. `vmware.composite.network.portgroup.vlan.set` reconfigures the VLAN of an **existing** distributed portgroup — the sibling write to `network.portgroup.create`, which set the VLAN only at create time — so an operator can add the native/untagged VLAN 0 to a trunk (or change a portgroup's access/trunk VLAN) on the governed `requires_approval` write path; the spec **replaces** the current VLAN config (no merge) and a request that already matches returns `status="unchanged"` with no write (#3787). `vmware.composite.datastore.refresh` asks a host to re-probe a datastore's backing volume (`RefreshDatastore`, plus `RefreshDatastoreStorageInfo` when `storage_info=true`) and reads the fresh `Datastore.summary` back, so a grown NFS export's capacity/free-space becomes visible without dropping to SSH/govc — a `safe`, idempotent read via the VI-JSON / standalone-ESXi SOAP seam (#3789 / #3790, refs #3534). No schema migrations in this release (alembic head stays `0102`). | No config action required. |
| **v0.35.8** | Governed Keycloak group lifecycle lands on the `keycloak-admin-26.x` connector — `keycloak.group.list` / `keycloak.group.member.list` (safe reads) and the approval-gated writes `keycloak.group.create` (with an `attributes` map), `keycloak.group.update_attributes`, `keycloak.group.member.add`, `keycloak.group.member.remove` — so a tenant's claim-bearing role groups can be bootstrapped through policy / audit / approval (#3793). Agent permission grants are now enforced on the token's `agent:<name>` client identity (the `azp` claim), not only its service-account `sub`, so grants created via `agent grant create` finally apply to live agent tokens; `--principal-kind user-agent` extends the same to a human who authenticates as an agent (#3796). No schema migrations in this release (alembic head stays `0102`). | **Review any pre-existing `agent_permission` rows before upgrading.** Because no agent grant enforced before, a latent (until now inert) `deny` / `needs-approval` / `auto-execute` grant begins enforcing on upgrade. No other config action required. |
| **v0.35.9** | The vSphere PBM (Storage Policy) SOAP path now sends the vim session cookie as a `vcSessionCookie` header on every `/pbm` request, so governed storage-policy writes (`vmware.composite.storage_policy.create` / `delete`) authenticate against vCenter's PBM endpoint instead of faulting `NotAuthenticated`; an expired vim session self-heals with a single re-login, and a fault that persists past a fresh login is surfaced as a connector-side transport defect rather than a stale credential (#3811). Composite operations that report a load-bearing failure by returning a terminal-error envelope carrying an `error`-severity issue now dispatch as first-class errors — `result_status="error"`, HTTP 500, and an `error` audit row — instead of being recorded `ok` / 200 (#3812). No schema migrations in this release (alembic head stays `0102`). | No config action required. |
| **v0.35.10** | The operator console serves its static assets (`/ui/static/...`) with `Cache-Control: no-cache` so a deploy can no longer strand a returning browser on a previous release's cached bundle, and a Dockerfile build gate asserts the Tailwind bundle clears a size floor and carries the console's own selectors (#3828). `vmware.composite.storage_policy.create` is now idempotent — it adopts an existing tag category / tag / matching policy instead of failing `ALREADY_EXISTS`, and surfaces a genuine category/policy conflict or a no-id `PbmCreate` as a retryable `error`-severity result (#3831). The `k8s` WCP-SSO `/wcp/login` leg now honours the target's `tls_server_name`, so a Supervisor reached through a NAT alias verifies instead of failing hostname checks (#3833). No schema migrations in this release (alembic head stays `0102`). | No config action required. |
| **v0.35.11** | A `k8s` WCP-SSO (vSphere Supervisor) target whose `/wcp/login` succeeds with a `session_id` but returns `kube_config: null` (Supervisor 9.x behind the Foundation load balancer) is now probeable: the connector treats the embedded kubeconfig as optional and synthesises the client configuration from the login host/port, the target's pinned CA + `tls_server_name`, and `session_id` as the bearer — matching `kubectl vsphere login` — while a genuinely malformed non-null `kube_config` still raises and the target's `verify_tls` overrides any embedded `insecure-skip-tls-verify` (#3836, closes #3835). No schema migrations in this release (alembic head stays `0102`). | No config action required. |
| **v0.35.12** | An approved, `dangerous` `k8s.apply` that the API server accepts (HTTP 200) but does not persist is no longer recorded as a false-positive `ok`: `_apply_one` verifies the applied object came back with a populated `metadata.resourceVersion` on the real-apply path and raises `ApplyNotPersistedError` (→ dispatcher `error`) when it did not, while server dry-run previews — which legitimately return no `resourceVersion` — are unaffected (#3838, closes #3839). Static-kubeconfig `k8s` targets now dial the operator-reachable `target.host`/`port` and verify TLS against `tls_server_name` instead of the `server` embedded in the kubeconfig — bringing the static-kubeconfig path to parity with the WCP-SSO path so a target whose kubeconfig names an unroutable internal VIP is reachable, while a host-less target keeps the embedded `server` (#3846, closes #3845). No schema migrations in this release (alembic head stays `0102`). | No config action required. |
| **v0.35.13** | New optional setting `vault_oidc_role_by_tenant` (env `VAULT_OIDC_ROLE_BY_TENANT`, via the chart's `extraEnv`): a comma-separated `<tenant-uuid>=<role>` map that selects a per-tenant Vault JWT login role, below the per-target override and the check-runner role and above the global `vault_oidc_role`; the empty default keeps every tenant on `vault_oidc_role` byte-for-byte, and a malformed entry fails the pod start (#3852 / #3853). The CLI parked hint no longer says to re-dispatch after approval and prints the approval id (#3803). No schema migrations in this release (alembic head stays `0102`). | No config action required. To isolate tenants' Vault access, provision one role per tenant (policy + `bound_claims`) in Vault first, then set `VAULT_OIDC_ROLE_BY_TENANT`. |
| **v0.35.14** | New `vmware-rest-9.0` composites `vmware.composite.vm.resource_allocation.show` (`safe`) and `.set` (`caution`, `requires_approval=True`) read and change a VM's CPU / memory limit + reservation via one gated `ReconfigVM_Task` carrying only the requested fields (#3880 / #3881). The VCF Automation connector logs into the 9.1 tenant plane via a refresh-token exchange (a `refresh_token` field in the target secret, else a CSP mint when the target version is `>= 9.1`, else the 9.0 password body with 400 fallback), and `vcfa.provider.health` returns a new structured `{provider_plane, api}` shape instead of the `/cloudapi/1.0.0/site` identity fields (#3865 / #3882). No schema migrations in this release (alembic head stays `0102`). | No config action required. For a VCF Automation 9.1 target whose appliance does not serve the CSP login, add a `refresh_token` field (a VCF Automation API token) to the target's secret. Consumers parsing `vcfa.provider.health` must read the new `provider_plane` / `api` keys. |
| **v0.35.15** | **BREAKING (MCP):** a `list_targets` page over the JSONFlux threshold (more than 50 rows or 4 KB) returns the reducer summary plus a result `handle` instead of inline `targets`; `GET /api/v1/targets` and `meho targets list` are unchanged (#3858 / #3888). Nine typed ops on the VCF Automation `vcfa-rest-9.0` connector for bootstrapping a tenant (org / role / user / API token / project create, token revoke, right + role list, tenant login test); the writes are `caution` or `dangerous` with `requires_approval=True`, and `api_token.create` writes the refresh token straight to a caller-named Vault path (#3890 / #3891). The Claude Desktop `.mcpb` launcher injects the internal CA in-process (#3855 / #3887). No schema migrations in this release (alembic head stays `0102`). | No config action required. MCP clients that read `list_targets.targets` unconditionally must branch on `handle` and read the rows with `result_query`. Claude Desktop users re-install the rebuilt `.mcpb`. `vcfa.provider.api_token.create` needs Vault write access for the operator's identity at the chosen `store_secret_ref`. |
| **v0.35.16** | **BREAKING (connector op):** `vcfa.provider.api_token.create` (new in 0.35.15) now requires `vault_target`, the name of a Vault-connector target in the caller's tenant. The minted token is written under that target's Vault role (`extras.vault_role`), as a governed `vault.kv.patch` / `put` on it would be; the caller's policy for those ops on that target is checked before the appliance is called, and the park card carries a `permission_preflight` for the write (#3895 / #3896). No schema migrations in this release (alembic head stays `0102`). | No config action required. Callers of `vcfa.provider.api_token.create` add `vault_target`. The named Vault target must carry its own `extras.vault_role` with create + update on `store_secret_ref`, and the caller's policy for `vault.kv.patch` / `put` on it must not deny. |
| **v0.35.17** | `ask_docs` can take its answer from a `corpus-http` collection's own answer endpoint instead of the backplane's model: a collection opts in with `"answer": "upstream"` in its `backend.ref` (optionally `"answer_endpoint"`), off by default (#3911 / #3919). New optional setting `CORPUS_ANSWER_TIMEOUT_SECONDS` (default `60`) bounds that answer call; keep it below the read timeout of any proxy in front of the documentation service, so the backplane gives up first and returns a typed 503. On an opted-in collection, a 4xx from the answer endpoint is a 502 `upstream_rejected` and a rate-limited answer model a 503 `upstream_rate_limited` that forwards `Retry-After`; MCP returns the upstream answer wrapped as untrusted text. `product` / `version` now reach a collection's backend only through two per-collection gates in `backend.ref`, both off by default: `"scope": "soft"` (a soft ranking scope) or `"scope_filters": true` (hard `metadata_filters`). With neither, they are no longer sent; 0.35.16 sent them as `metadata_filters`, which the shared VMware documentation service ignored (#3912 / #3917). Docs calls now log new fields: `hit_chunk_ids` and `hit_source_refs` on the search and `ask_docs` events, plus `cited_chunk_ids` and `answer_source` on the `ask_docs` events. They hold chunk ids and source references only, never query, chunk or answer text. New optional setting `DOCS_DEBUG_LOG_QUERY_TEXT` (default `false`): when `true`, the local `ask_docs` query variants are written to the log as one debug record, even under the default INFO log level. A search that asks for a product or version and finds nothing logs a `docs_search_scoped_zero_hits` warning and increments the new counter `docs_search_scoped_zero_hits_total`; the optional starter PrometheusRule gains a `meho.docs` group with the `MehoDocsScopedZeroHits` alert (#3915 / #3918). Base-image openssl / pcre2 and PyJWT / urllib3 security patches, with a build-time minimum-version check on the patched system packages (#3921, #3910). No schema migrations in this release (alembic head stays `0102`). | No config action required and no required values change: every new collection setting stays off until an operator turns it on. To switch a collection to upstream answers, re-send its full existing `backend.ref` with `"answer": "upstream"` added (`meho docs collections update <key> --backend-type corpus-http --backend-ref '<json>'`; the ref is replaced as a whole). A change to only `answer` / `answer_endpoint` keeps the collection's readiness. Setting `scope` or `scope_filters`, like any other `backend.ref` change, resets the collection to `provisioning` until `meho docs collections probe <key>` succeeds. A collection whose backend applied `product` / `version` as filters sets `"scope_filters": true` to keep that. Keep `DOCS_DEBUG_LOG_QUERY_TEXT` unset or `false`; set it to `true` only while debugging retrieval, because it puts query text in the logs. With `prometheusRule.enabled: true`, the `MehoDocsScopedZeroHits` alert renders with its defaults under `prometheusRule.docsScopedZeroHits`: `threshold: 5` searches in `window: 1h`, `for: 15m`, `severity: warning`. A local `ask_docs` counts once per query variant (up to 4), so two scoped asks that find nothing reach the threshold; raise it if that is too noisy. |
| **v0.35.18** | Seven new `vmware-rest-9.0` composites for teardown: six deletes (`vmware.composite.network.portgroup.delete`, `vmware.composite.host.standard_portgroup.delete`, `vmware.composite.folder.delete`, `vmware.composite.datastore.file.delete`, `vmware.composite.content_library.delete`, `vmware.composite.content_library.item.delete`; all `destructive`, `requires_approval=True`) and `vmware.composite.datastore.dir.create` (`caution`, `requires_approval=True`). Each one refuses an object that is still in use and lists the reason in `blockers` (#3339 / #3925). No schema migrations in this release (alembic head stays `0102`). | No config action required. An upgrade from 0.35.16 also brings the 0.35.17 changes, so read the v0.35.17 row too. It needs no config action either, with one exception: a docs collection whose backend used `product` / `version` as filters must set `"scope_filters": true` in its `backend.ref` to keep that. |
| **v0.35.19** | First release since v0.35.2 to carry a schema migration — the alembic head advances **`0102` → `0103`** (#3951). `0103` replaces the function behind the `audit_log` append-only trigger. It now allows exactly one kind of `UPDATE` (`raw_payload` from a value to `NULL`, every other column unchanged) and still rejects every other `UPDATE` and every `DELETE`. This lets the weekly `raw_payload` age-off run on PostgreSQL; since 0.34.0 the trigger rejected it, so `raw_payload` was never cleared. **Security:** `pfsense.config.show` now replaces known secret fields and known secret shapes in the returned `config.xml` with `***REDACTED***`, adds `redacted_count`, and fails closed (`config_xml: null` with an `error`) when it cannot scan the file (#3946). The op stays `safe`. Free-text fields can still hold secrets that someone typed in, and the answer is no longer a restorable backup. pymongo 4.18.2 and fsspec 2026.9.0 fix three HIGH CVEs (#3950). Docs hits gain `score_kind`, `upstream_url`, `upstream_page` and a derived `title`, and `source_url` is the `upstream_url` when the hit's own source is not an `https` link (#3913 / #3949). | No config action and no settings change. The migration is applied by the `pre-install,pre-upgrade` migration Job (`alembic upgrade head`); no manual schema step. A `helm rollback` across this upgrade keeps `0103` (Helm does not undo migrations), which is safe: an older image tolerates the newer schema (`db_ahead=true`). After the upgrade, the first age-off run empties `raw_payload` on every row older than `auditRawPayload.retentionDays` (default 90) in one `UPDATE`. It runs one `auditRawPayload.pruneIntervalSeconds` (default 7 days) after a backplane pod starts, and a pod restart starts the wait again. On a large `audit_log`, this first run can take a while. Do not grant `TRIGGER` or `TRUNCATE` on `audit_log` (`GRANT ALL` includes both) to roles that do not own the table. Before this version, every call of `pfsense.config.show` saved the full config, secrets included, in `audit_log.raw_payload`. The age-off removes those copies once they are older than the retention window; database backups keep them until the backups expire. If you used the answer of `pfsense.config.show` as a config backup, take backups another way. |
| **v0.35.20** | New `read_docs` reads the text around a docs hit, its whole page or its section: an MCP tool in the docs add-on, REST `POST /api/v1/read_docs`, `meho docs read` and a console button (#3948 / #3953). It is off for every collection until an operator turns it on. Two new `safe` pfSense reads, `pfsense.user.list` and `pfsense.route.static.list`, return allow-listed fields only (#3954 / #3956). **Security:** the CLI release binaries are built with Go 1.26.9 and fix nine Go standard-library flaws (#3957). `pydantic-ai-slim` 2.53.0 fixes CVE-2026-107286 (HIGH) and brings `anthropic` 1.12.1 and `openai` 3.26.1; the Anthropic agent builders pin `max_tokens=4096`, so agent requests stay the same (#3966). No schema migrations in this release (alembic head stays `0103`). | No config action and no settings change. Install the v0.35.20 CLI to get the Go fixes; the image and the chart hold no Go code. When `SSL_CERT_FILE` is not set, LLM calls now trust the image's system CA store instead of the bundled `certifi` list (#3966); public endpoints still verify, and with `SSL_CERT_FILE` set nothing changes. Contributors who build the CLI need Go 1.26.9 or later. To turn on `read_docs` for a collection: (1) run a doc service version that offers the read endpoint, and point its caller-header setting at `X-Meho-Caller`; (2) make sure `UI_SESSION_ENCRYPTION_KEY` is set on the backplane (the chart sets it when `uiConsole.enabled: true`), or every read fails with 503; (3) re-send the collection's full `backend.ref` with `"read": "upstream"` added (optionally `"read_endpoint"`): `meho docs collections update <key> --backend-type corpus-http --backend-ref '<json>'` (the ref is replaced as a whole). Changing only `read` / `read_endpoint` keeps the collection ready. |
| **v0.35.21** | **Security:** the PowerShell-based connectors (`msad`, `winsrv`, `wsfc`, `hyperv`, `windows_dns`, `holodeck`) now escape all five single-quote characters and refuse non-string values (GHSA-v2v2-4gh2-m4q8, critical). `winsrv.power.reboot` and `winsrv.power.shutdown` now refuse a `message` that is longer than 512 characters, holds double quotes, backslashes or control characters, or starts with `/` or `-`. Two new `destructive` ops, each with `requires_approval=True`: `vault.kv.metadata.delete` fully removes a Vault KV v2 secret (#3424 / #4007), and `vmware.composite.cluster.drs_rule.delete` removes a DRS rule from a vCenter cluster (#4005 / #4008). The Claude Code plugin (0.30.2) and the Claude Desktop bundle now ask for `offline_access` (#3995 / #3996). The plugin uses mcp-remote 0.1.39 behind a login guard: a login nobody finishes stops after `MEHO_MCP_LOGIN_TIMEOUT` seconds (default 300, capped at one day), and an expired login fails at once (#3961 / #3999). Client lockfiles: `proxy-addr` 2.0.8 and `undici` 7.30.0 (#3994). No schema migrations in this release (alembic head stays `0103`). | Upgrade soon, because of the PowerShell fix. No backplane settings change. (1) **Realm admins:** the `meho-mcp` client must offer `offline_access` as an optional client scope. `meho admin keycloak bootstrap-clients` already sets this up. Without it, the plugin and bundle login fails with `invalid_scope`. Recommended: set `client.offline.session.idle.timeout=172800` (48 hours) on `meho-mcp`; without it, the realm's offline idle default applies (30 days by default). (2) **Plugin users:** run `claude plugin update meho@meho`, restart Claude Code, and log in once. The saved login moves to a new folder, so the old one is not used. (3) **Claude Desktop users:** install `meho-claude-desktop-0.35.21.mcpb` from the release to get `offline_access` and the lockfile updates. (4) Before `vault.kv.metadata.delete` can run against a Vault target, that target's Vault role needs `read` and `delete` on the KV metadata path (`<mount>/metadata/<path>`). Without them, the approval card shows "will be denied". (5) A `winsrv` reboot or shutdown call whose `message` breaks the new rule is refused before it runs or waits for approval. |
| **v0.35.22** | **Security:** the raw-payload age-off counts its interval from its last recorded run, not from pod start (#4010 / #4012). Before, on a deployment that restarted more often than the interval, it never ran, and pre-redaction answers, which can hold secrets, stayed past the retention window. Every run writes its `audit.raw_payload.prune` audit row, also when it emptied 0 rows. Three new `destructive` ops, each with `requires_approval=True`: `keycloak.user.delete`, `keycloak.group.delete` and `keycloak.client.delete` (#3944 / #4009). The four vCenter DRS operations (`drs_recommendations`, `drs_rule.create`, `drs_vm_host_rule.create`, `drs_rule.delete`) read the whole `configurationEx` and work on vCenter 8.0.x (#3617 / #4020). No schema migrations in this release (alembic head stays `0103`). | No config action and no settings change. (1) About one minute after each backplane pod starts, the age-off reads its newest recorded run. If there is none within the last `auditRawPayload.pruneIntervalSeconds` (default 7 days), it runs at once, on each replica. So if the age-off has not run since 0.35.19, the large first `UPDATE` described in the v0.35.19 row starts about one minute after this update rolls out, not a week later. On a large `audit_log`, it can take a while. Each pod logs `audit_raw_payload_retention_scheduled` with `last_run_at` and `next_run_in_seconds`. (2) The Keycloak deletes use the target's existing admin credential, like the other Keycloak writes. The CLI verbs first preview and print a hash; run the same command again with `--preview-hash <hash>` to ask for approval. |
| **v0.36.0** | First release since v0.35.19 to carry schema migrations: the alembic head advances **`0103` → `0115`** in 12 steps. All of them only add; no `upgrade()` drops or renames a column or table. New tables: `request_usage_event` (`0107`), `kb_revision` (`0110`, which copies in every current kb text), `topology_identity_state` and `topology_scope_manifest` (`0111`), `agent_announcement_sequence` (`0114`), `sandbox_mode_state` and `sandbox_delete_grant` (`0115`). New columns: `service_principal_grant.revoked_reason` (`0104`), `approval_request.idempotency_key` (`0105`), `audit_log.event_class` (`0106`, NOT NULL with a CHECK), `graph_node.source_scope` (`0108`, which also saves a copy of the graph), convention history `change_kind` and `request_id` (`0109`), the announcement claim columns (`0112`), `agent_announcement.seq` (`0114`, which numbers every stored announcement) and `audit_log.sandbox_mode` (`0115`). All 12 steps run in one transaction in the migration Job. `0106` checks every `audit_log` row, so on a large audit log the upgrade takes longer, and audited calls on the old pod wait until the steps finish. Breaking changes are listed in the release notes. The main ones: `meho admin keycloak bootstrap-clients` drops `--tenant-role` and `--admin-group-name` (#4596); only registered agents may post announcements, and Broadcast carries announcements only (#4189, #4296, #4227); every DELETE loaded from a vendor API file waits for a second person (#4250). **Security:** logins through the shared `meho-cli` and `meho-mcp` clients all got `tenant_admin` (#4596); machine logins could create standing grants (#4619); approval requests stored secret values (#4156); ingested SDDC Manager credential reads and `bind9.config.show` returned secrets without approval (#4620). | (1) Back up the database before the upgrade. The migration Job runs `alembic upgrade head` as before; no manual schema step. A `helm rollback` keeps the new schema, which the older image accepts (`db_ahead=true`). The topology cut-over (`python -m meho_backplane.topology.scope_repair`) is optional; after it, a downgrade below `0111` is refused. (2) Keycloak: run the new `meho admin keycloak bootstrap-clients` without the two removed flags, then put each person in exactly one of the five `MEHO-*` groups; a person in two groups can no longer log in (#4645). If you set another idle limit on `meho-mcp`, pass `--mcp-offline-session-idle` on every run (#4240). (3) Load the vCenter 8.0 and 9.0 connectors again with the same spec files, so the new approval rules reach their stored operations (#4250, #4627, #4762). Load the SDDC Manager connector again from your original vendor API file, into the same connector and tenant: `meho connector ingest --product sddc --version 9.0 --impl sddc-rest --spec file:///abs/path/to/spec.yaml`, plus `--tenant-id <tenant-uuid>` for a tenant connector (#4620). `--catalog sddc/9.0` is not enough: it loads only nine inventory reads, not the credential reads. `meho connector review` lists the operations that still need a new load. Revoke standing grants that cover vendor-named deletes such as `Destroy_Task` (#4643). (4) Agents that post announcements must run as hosted agents or with a registered agent's token (#4189). Tools that read operation, approval or check events from the live feed must read the audit log instead (#4296). (5) Delegated approval decisions are refused unless `config.approvalAllowDelegatedDecision: "true"`, which is meant for lab deployments (#4203). (6) About one minute after the new pods start, three weekly clean-ups may delete a large backlog: announcements and topology history older than 90 days, sensor results older than 7 days (#4247). To keep more, raise `broadcastAnnouncement.retentionDays`, `topology.historyRetentionDays` or `CHECKS_EVIDENCE_RETENTION_DAYS` before the upgrade. (7) The usage reports (`meho retrieval usage`, `meho retrieval retire-checklist`, `meho audit reflex`) need `REQUEST_USAGE_RETENTION_DAYS` (#4188, #4209). Flight-recorder traces recorded before the upgrade no longer open. (8) Claude Desktop users install the new bundle and log in once more (#4245); Claude Code users run `claude plugin update meho@meho` (#4241). Install the v0.36.0 CLI for the Go fix (#4692). New features stay off by default: `corePostgres.enabled`, `coreKeycloak.enabled`, `coreVault.enabled`, `resultCache.enabled`, `sandboxMode.enabled`, `AUDIT_WRAPPER_ROWS_RETIRED`. |
| **v0.37.0** | No schema migration in this release (alembic head stays `0115`). **Security:** the flight recorder no longer stores the request and answer bodies of seven typed deployment and depot operations (`sddc.domain.validate`, `sddc.domain.create`, `installer.sddc.spec.validate`, `installer.sddc.bringup.start`, `installer.sddc.bringup.retry`, `installer.composite.sddc.bringup`, `installer.system.depot.set`), which hold deployment passwords and licence keys (#4856). `filelock` 4.2.4 fixes CVE-2026-112940, and the image scan also skips Pillow CVE-2026-112398 until 2026-11-30 (#4865). **Breaking:** `sddc.license.list` returns `key_masked` instead of `key`, and `vrops.license.info` now masks with the same rule, dashes kept (#4853). New typed operations: VM snapshots (#4846), VM hardware and CD drives (#4843), vSphere licences (#4847), vCenter appliance local accounts (#4851), vCenter alarms (#4852), the Site Recovery Manager connector (#4799), HCX reads (#4798), GitHub repository create and view (#4832, #4838), VCF Automation network, deployment and image operations (#4795, #4797). Fixed: `vault.kv.patch` asks for `read` + `update` before it waits for approval (#4837); sensors check their rule against the full result (#4819). | (1) From 0.35.x, do the v0.36.0 row first. (2) Tenants with the flight recorder on: traces written before the upgrade keep the bodies of the seven operations until they expire. Check the trace retention, and change (rotate) the passwords and keys that went through these operations if needed. (3) Scripts that read `key` from `sddc.license.list` must read `key_masked`. (4) `vmware.appliance.local_account.password.set` can wait for approval only with approval custody on (`approvalHandoff.enabled` and `approvalHandoff.secretName`; `GET /ready` shows `features.approval_custody`). The approver needs Vault read access to the password path, and the vCenter service account needs the SSO group `SystemConfiguration.BashShellAdministrators` for the two account changes. (5) Install the v0.37.0 CLI. No settings change; the built-in OpenBao (`coreVault`, off by default) gets `coreVault.unseal.resources` (#4769). |
| **v0.38.0** | Three schema migrations: the alembic head advances **`0115` → `0118`**. All of them only add: `0116` the column `check_dashboard_sensors.last_member_state`, the state of each sensor as its dashboard counts it (#5114); `0117` the table `service_principal_read_scope` (#5126); `0118` the column `runner_principal.wire_version` (#5168). Nothing changes at the upgrade itself. The new columns start empty. A service principal without a read scope may read every target, as before. The first check after the upgrade records each sensor's state without a mail, so the upgrade sends no burst of mails for problems the dashboard already shows. After a rollback, every service principal reads every target again. A satellite runner on another wire version is refused with HTTP 409 `runner_wire_version_mismatch`. A runner that sends no version counts as version 1, so runners in use today keep working (#5168). More generic vCenter changes become `dangerous` and wait for approval, after the next catalog ingest (#5117). The audit parameter hash now has a key, so a hash from before the upgrade cannot be compared with one from after it. Requests that wait for approval during the upgrade still work (#4907). | Back up the database. Run the catalog ingest of `vmware/9.0` and `vmware/8.0` again, so the new vCenter approval levels take effect. If a satellite runner logs `runner_wire_version_mismatch`, update the side that the message names. Do not compare audit parameter hashes across the upgrade. Full list: the `[0.38.0]` CHANGELOG section. |
| **v0.39.0** | Nine schema migrations: the alembic head advances **`0118` → `0127`**. All of them only add: `0119` the approval status `withdrawn` and its two columns, `0120` the table `tenant_operation_setting`, `0121` the table `ingested_auth_profile`, `0122` the table `operation_catalog_state`, `0123` `operation_group.code_text_hash`, `0124` the runner package set column, `0125` `endpoint_descriptor.owner_package`, `0126` `approval_request.release_id`, `0127` the table `operation_policy_override`. After a rollback to v0.38.0, a request withdrawn under v0.39.0 breaks v0.38.0's read of that request and its list of all approvals (`status=all`) with a server error, because v0.38.0 does not know the status `withdrawn`; a list of one status still works. The upgrade ends every approval that still waits: a `pending` request from an older release expires with the reason `release_changed`, and an approved request from an older release that has not run is refused (#5170). With the built-in PostgreSQL the migration now runs in the `migrate` init container of the MEHO pod, not in a hook Job (#5248). A vCenter multi-step write step is checked against the grants of the connector the target uses, `vmware-rest-8.0` for vCenter 8.0.x (#5222). The Vault policy, identity and token operations log in with the target's `vault_role` and do not fall back (#5290, #5328). The Valkey and busybox images are pinned by digest, and `docker.io/busybox` maps to `<registry>/library/busybox` (#5299). Operator changes to an operation's risk level and approval flag are now stored apart from the value in code, in `operation_policy_override` (#5260). They stay after a restart and a re-ingest. An edit can only make an operation stricter; lowering a risk level needs a pull request. Turning approval off needs `platform_admin`, a reason and a fresh sign-in (REST) or the console; it is never allowed for a destructive operation, and the MCP tool `meho_connector_edit_op` can no longer do it. A tenant admin's change to a built-in operation applies to their tenant only; a platform admin removes it with `meho connector remove-override --tenant <uuid>`. New setting `FRESH_SIGN_IN_MAX_AGE_SECONDS` (default `300`). | Back up the database. Decide waiting approvals before the upgrade, or ask the requesters to send them again. With the built-in PostgreSQL, run `helm upgrade` with `--wait`. Run the catalog ingest of `vi-json.yaml` again for `vmware/9.0` and `vmware/8.0` (#5255), and ingest again every connector made with `--auth-scheme` (#5152). Write step grants for vCenter 8.0.x targets again with `vmware-rest-8.0`. Give each Vault target's `vault_role` the rights its policy, identity and token calls need. With your own image registry, copy every line of `images.txt`. Edits to risk levels and approval flags made before this release were written to the operation row, so the next start (typed) or re-ingest (ingested) puts the value from code back: re-apply each stricter edit once with `meho connector edit-op`, and check `meho connector overrides --reduced-approval` after the upgrade. Scripts that turned approval off with a plain API token or through MCP must change: use the console, or the CLI right after `meho login`. Full list: the "Breaking changes" and "Steps after the upgrade" parts of the `[0.39.0]` CHANGELOG section. |
| **v0.40.0** | Three schema migrations: the alembic head advances **`0127` → `0130`**. Each one only adds a column: `0128` `targets.secret_field_map` (#5209), `0129` `approval_request.rerun_count` (#5421), `0130` `approval_request.target_hash` (#5520). Requests made before the upgrade have no target hash, so MEHO skips the target check for them. The upgrade ends every approval request that still waits, as in v0.39.0: a `pending` request from v0.39.0 expires with the reason `release_changed`. Agents act with operator rights, so an agent token gets 403 `insufficient_role` on every route that needs `tenant_admin` (#5508). `vault.kv.read` and `vmware.composite.vm.guest.env.read` return names without values (#5521), and `vault.token.create` returns no token (#5527). A secret ref in an operation parameter is refused with `vault_credentials_read_error` when it is outside the caller's tenant path, or when it is a `gsm:` ref of a project that the new setting `GSM_PARAM_ALLOWED_PROJECTS` (empty by default) does not list (#5511). On a Vault install with `checkRunner.enabled: true`, no Sensor runs until `VAULT_CHECK_RUNNER_ROLE` names a Vault role other than `VAULT_OIDC_ROLE`, and event intake logs in with the same role (#5511, #5529). An approve on the command line or REST needs a fresh sign-in: the sign-in must be at most `FRESH_SIGN_IN_MAX_AGE_SECONDS` old (chart `config.freshSignInMaxAgeSeconds`, default 300), and one sign-in gives one approval. `meho approvals approve` opens the browser sign-in for this. A long-lived token gets `401`. The web interface does not change (#5399). Generic vCenter calls that stop, restart, disconnect, remediate or open access, and generic vCenter reads that return credentials, wait for approval after the next catalog ingest (#5441, #5525). `linux.file.read` and `linux.log.tail` read only under `/etc`, `/var/log`, `/var/lib` and `/run` and a few named system files, check the real path with every symlink followed, and refuse key, token and password files; on a host where `/var/log` is a symlink, reads under it are refused (#5524). | Back up the database. Decide waiting approvals before the upgrade, or ask the requesters to send them again. On a Vault install with `checkRunner.enabled: true`, create a Vault role for the check runner and set `VAULT_CHECK_RUNNER_ROLE` to it through `extraEnv`, or turn `checkRunner.enabled` off. The role's policy covers the secrets your Sensors read and the event source secrets (`secret/data/tenants/+/event-sources/*` and the matching `secret/metadata/` path); recipe: [`cross-repo/vault-provisioning.md` § "Bounding the check-runner principal"](cross-repo/vault-provisioning.md#7-bounding-the-check-runner-principal-2642). Put the secrets that operations name in parameters (for example `secret_env`, `password_ref`, `guest_secret_ref`) under the caller's tenant path, `tenants/<tenant_id>/` with the default prefix. List the Google projects of `gsm:` refs in parameters in `GSM_PARAM_ALLOWED_PROJECTS`, comma-separated. Existing Keycloak realm: on each client that people use for `meho login` (`meho-cli` by default), turn on the standard flow and the redirect address `http://127.0.0.1:*`, for example with the operation `keycloak.client.update`. Leave the PKCE method empty: `meho login` sends no PKCE, and Keycloak checks PKCE at the device login too, so a required method refuses every `meho login` with `invalid_request` ("Missing parameter: code_challenge_method"). A realm that MEHO v0.40.0, v0.41.0 or v0.42.0 made (the built-in Keycloak, or `meho admin keycloak bootstrap-clients`) has `S256` on `meho-cli`: clear it, for example with `keycloak.client.update` and the representation `{"attributes": {"pkce.code.challenge.method": ""}}`, or in the admin console (Advanced → Proof Key for Code Exchange). Do not run `meho admin keycloak bootstrap-clients` for this: on an existing realm it also rewrites the `meho-cli` and `meho-mcp` clients and their tenant and role mappers. Until then, approve in the web interface. Load the generic vCenter connectors `vmware-rest-9.0` and `vmware-rest-8.0` again with `meho connector ingest` and the same API files you used before. `--catalog vmware/9.0` and `--catalog vmware/8.0` load only a small API file that ships with MEHO: use them only if you loaded that file before. Built-in OpenBao (`coreVault.enabled: true`) that you set up by hand: first put a root token into the Secret `<release>-core-vault-init` (key `token`); the new setup Job takes OpenBao over with it and then revokes it (#5362). A person in several tenants picks one with `meho tenants use <name>`, or sets `MEHO_TENANT` for the Claude Code plugin or the "tenant" setting of the Claude Desktop bundle; in this release the web interface answers `tenant_not_chosen` for such a person (#5392, #5444, #5445). Install the v0.40.0 CLI. Scripts must change: a script that needs a secret value runs as a person or a service principal and sends `reveal_secret: true`; use `vault.token.create_and_store` in place of `vault.token.create`; do tenant admin work as a person or with a service login; approve in the web interface or with the CLI, not with a long-lived token; use the new names of the inventory connector (#5407). Read kernel parameters with `linux.sysctl.read`, not with `linux.file.read`. Full list: the "Breaking changes" and "Steps after the upgrade" parts of the `[0.40.0]` CHANGELOG section. |
| **v0.41.0** | No schema migration in this release (alembic head stays `0130`). **Security:** on a vCenter 8.0 target, the generic reads of a content library, a local library, a subscribed library and a Supervisor container image registry return every secret field as `[REDACTED:param_name]`, and after the next load of the connector they wait for approval, the same as on vCenter 9.0 (#5541). The Claude Code plugin (0.31.1) and the Claude Desktop bundle ship `qs` 6.17.0 with the upstream fix for CVE-2026-110816 (#5150). MEHO reads from the login whether a person is in the SA-Operators group of the current tenant; approvals do not use it yet. The new setting `JWT_SELF_APPROVER_GROUP` (default `MEHO-SA-Operators`) names the group for a login without a tenant list (#5394). | Load the generic vCenter connector `vmware-rest-8.0` again with `meho connector ingest` and the same API files you used before, so the approval of these reads takes effect. The small API file that `--catalog vmware/8.0` loads does not have these reads: if you loaded only that file, skip this step. Claude Desktop users install `meho-claude-desktop-0.41.0.mcpb` from the release; Claude Code users run `claude plugin update meho@meho` and restart Claude Code. No settings change. A realm that the built-in Keycloak or `meho admin keycloak bootstrap-clients` of v0.40.0, v0.41.0 or v0.42.0 made has the PKCE method `S256` on `meho-cli`, so every `meho login` fails with `invalid_request`: clear it, as the v0.40.0 row says. Full list: the `[0.41.0]` CHANGELOG section. |
| **v0.42.0** | One schema migration: the alembic head advances **`0130` → `0131`**. It only adds the column `approval_request.reveal_secret`; requests made earlier get `false` (#5567). The upgrade ends every approval request that still waits, as every upgrade since v0.39.0 does (`release_changed`). Every operation hides secret-named fields in its answer; a person or a service principal gets the values with `reveal_secret: true` (#5567). On the command line and REST, only a token of the new approval client `meho-cli-approve` approves (setting `KEYCLOAK_CLI_APPROVE_CLIENT_ID`, chart `config.keycloakCliApproveClientId`). `FRESH_SIGN_IN_MAX_AGE_SECONDS` (chart `config.freshSignInMaxAgeSeconds`) is now the approval window, default 900, and the new `PER_ACTION_SIGN_IN_MAX_AGE_SECONDS` (chart `config.perActionSignInMaxAgeSeconds`, default 300) covers `destructive` approvals, turning approval off and lowering a risk level (#5548). An approval in the web interface needs a recent sign-in too; the `meho-web` client needs the `basic` and `acr` default scopes (#5583). `meho login` asks for a renewing login by default (#5546). The console session ends after 1 hour without use and after 10 hours at most (`UI_SESSION_ABSOLUTE_LIFETIME_SECONDS` now defaults to 36000) (#5551). At connect time MEHO refuses a target host name that does not resolve, unless the exact name is in `config.targetSsrfAllowlist`; a MongoDB target takes one host, and a Kubernetes target behind a proxy must use TLS (#5544). A connector package must name a connector kit range, or the overlay build and the start refuse it (#5590). | Back up the database. Decide waiting approvals before the upgrade, or ask the requesters to send them again. Keycloak of the chart: the upgrade adds `meho-cli-approve`, the missing scopes of `meho-web` and the renewing login of `meho-cli`; create the login flow `meho approval sign-in` by hand unless the company login is on. A Keycloak you run yourself: create `meho-cli-approve` by hand, give `meho-web` the `basic` and `acr` default scopes, and give `meho-cli` the optional `offline_access` scope; do not run `meho admin keycloak bootstrap-clients` for this on an existing realm. Recipe: `docs-site/install/keycloak-realm.md`. On an existing realm, set SSO Session Idle to 1 hour and SSO Session Max to 10 hours once. If you set `FRESH_SIGN_IN_MAX_AGE_SECONDS` for turning approval off, set `PER_ACTION_SIGN_IN_MAX_AGE_SECONDS` instead. Install the v0.42.0 CLI. Claude Desktop users install `meho-claude-desktop-0.42.0.mcpb` from the release; Claude Code users run `claude plugin update meho@meho` and restart Claude Code. Add `meho-connector-kit>=1.0,<2` to each connector package and build the overlay image again. Full list: the "Breaking changes" and "Steps after the upgrade" parts of the `[0.42.0]` CHANGELOG section. |
| **v0.43.0** | The last release with the VMware connectors built into the public image; from the next release on, they come as a separate connector package built on top of the public image ([decision record](decisions/2026-10-28-own-connectors-leave-the-public-tree.md)). One schema migration: the alembic head advances **`0131` → `0132`**. It adds no column: in every approval request that no longer waits, it replaces each secret-named value of the stored params with `[REDACTED:param_name]`, and a rollback does not bring the values back. A re-run of a failed approved run needs the params again when they held such a value (#5608). The upgrade ends every approval request that still waits, as every upgrade since v0.39.0 does (`release_changed`); a change of the connector packages in the image now does the same (#5602). A caller whose own Vault read of a target's secret is refused gets the refusal also when another caller's login to that target is cached, over SSH too (#5619, #5603). Ingesting into the built-in scope and deleting built-in connector rows need `platform_admin` (#5607). Setting, changing or removing a target's `vault_role` or `vault_mount` needs `platform_admin`; other callers get 403 `vault_login_role_requires_platform_admin` (#5609). In the console, running or previewing an operation, writing a Vault secret and driving a runbook run need the `operator` role; a `read_only` session gets 403 `operator_required` (#5605). A mail recipient whose part before the `@` holds a character other than letters, digits and `. _ + -` is refused (#5604). On the Linux server install (form 2), the update turns on the console login and the approval hand-off of credential writes (#5647). | Back up the database. Decide waiting approvals before the upgrade, or ask the requesters to send them again. Give `platform_admin` to the account that runs built-in connector ingests. Check that every caller of a target may read its secret in Vault, the check runner's Vault role too. Existing Keycloak realm: do not set the PKCE method of the `meho login` clients (`meho-cli` by default) to required (`S256`), and clear it where it is set; do not run `meho admin keycloak bootstrap-clients` for this on an existing realm (#5627). With more than one tenant, tie each extra Vault login role that a target names to one tenant with `bound_claims` (section 8 of [`cross-repo/vault-provisioning.md`](cross-repo/vault-provisioning.md)). Give the `operator` role to the people who run operations in the console. Use plain mail addresses; optionally set the mail relay to the same rule (Postfix: `allow_percent_hack = no`, `swap_bangpath = no`). Full list: the "Breaking changes" and "Steps after the upgrade" parts of the `[0.43.0]` CHANGELOG section. |
| **v0.44.0** | The first release whose public image has no VMware connectors; they come as a separate, signed connector package that runs on top of the public image, and a target of these products finds no connector in the public image ([decision record](decisions/2026-10-28-own-connectors-leave-the-public-tree.md), #5665). Three schema migrations: the alembic head advances **`0132` → `0135`**. They only add: `0133` two `web_session` columns, `0134` `replaced_at` on both grant tables (their unique indexes are built again), `0135` an index on `agent_announcement` (#5439, #5636, #5350). The upgrade ends every approval request that still waits (`release_changed`). The chart turns the per-person request limits on (600 operations per minute, 16 at the same time, 60 new MCP sessions per tenant and minute); they count in the chart's Valkey store (`broadcast.enabled`, on by default). A request body is capped at 32 MiB (#5708). `/metrics` and the `features` block of `/ready` need the metrics token: the chart makes the Secret `<release>-metrics-auth` and the ServiceMonitor sends it. The API docs pages are off unless `API_DOCS_ENABLED` is set (#5706). The separate database login of the running backplane stays off with your own PostgreSQL (the default) until you set `postgres.runtime.role` and `postgres.runtime.credentialsSecret`; the built-in PostgreSQL makes and uses the role `meho_app` (#5699). An ingested credential read waits for approval and an ingested licence read stays off, from the next ingest (#5700, #5718). Only an SA-Operator or a tenant admin approves another person's `dangerous` or `destructive` change (#5688). A `gsm:` target login is read only from a project in `GSM_PARAM_ALLOWED_PROJECTS` (#5702); the docs-service token goes only to `CORPUS_URL` or `CORPUS_ALLOWED_HOSTS` (#5696). | Back up the database. Decide waiting approvals before the upgrade. VMware users: run an overlay image built on this release that adds the VMware connector package. Keep `broadcast.enabled` on, or set `config.dispatchRateLimitPerMinute`, `config.dispatchMaxConcurrentOps` and `config.mcpSessionStartLimitPerMinute` to `"0"`. Give any scraper other than the chart's ServiceMonitor the token from `<release>-metrics-auth`. For the separate database login with your own PostgreSQL, create the role and its Secret before the upgrade, then set both `postgres.runtime` keys. Ingest your connectors again. Put approvers of dangerous changes in the SA-Operators group or give them `tenant_admin`. Set `GSM_PARAM_ALLOWED_PROJECTS` and `CORPUS_ALLOWED_HOSTS` where needed. Install the v0.44.0 CLI; Claude Desktop users install `meho-claude-desktop-0.44.0.mcpb`, Claude Code users run `claude plugin update meho@meho`. Full list: the "Breaking changes" and "Steps after the upgrade" parts of the `[0.44.0]` CHANGELOG section. |
| **v0.44.0** | The chart sets a metrics token by default (`metricsAuth.enabled: true`): it makes the Secret `<release>-metrics-auth` on the first install and keeps it on upgrades. `/metrics` and the `features` block of `/ready` answer only a caller that sends the token; the verdict and the checks on `/ready`, and `/healthz`, stay open. The API docs pages (`/openapi.json`, `/docs`, `/redoc`) are off unless `API_DOCS_ENABLED` is set. | The chart's ServiceMonitor sends the token by itself. A scrape config of your own needs the token: `kubectl get secret <release>-metrics-auth -o jsonpath='{.data.token}' \| base64 -d`. To keep your own token, set `metricsAuth.existingSecret`; to set none, `metricsAuth.enabled: false`. For the API docs pages on an instance where that is fine, add `API_DOCS_ENABLED: "true"` with `extraEnv`. |
| **v0.45.0** | Two schema migrations: the alembic head advances **`0135` → `0137`**. They change no existing row: `0136` adds the table `instance_settings_revision` (the history of settings imports; its rows cannot be changed or deleted), and `0137` adds `config_change` to the allowed audit event classes. An operation edit writes this class (#5655, #5794). While `0137` checks the existing audit rows, writes to the audit log wait. The upgrade ends every approval request that still waits (`release_changed`). The chart turns on the built-in PostgreSQL, Keycloak and OpenBao by default (`corePostgres.enabled`, `coreKeycloak.enabled` and `coreVault.enabled` are `true`) and connects MEHO to them: the database login, the OpenBao address and login role, the key for credential writes that wait for approval, and the NetworkPolicy egress by pod. With the built-in OpenBao, each tenant reads and writes only `secret/tenants/<tenant id>/` (#5654). Every token call and every agent runs only `safe` operations at once; the next row has the details (#5764). `meho approvals list` has a new `APPROVE` column after `RUN`, and the approval answers carry `may_approve` and `may_approve_reason` (#5763). An operation with a parameter that holds an address MEHO connects to waits for a person's approval, also with an override or a standing grant. This covers `pfsense.diag.ping`, `winsrv.storage.iscsi.connect` and `wsfc.witness.set`; the built-in `net.*` checks stay `safe` (#5787, #5796). An ingested licence operation stays off for every HTTP method (#5797). The startup probe allows 15 minutes for the first start (#5767). | **Bring-your-own installs, before the upgrade:** set `corePostgres.enabled`, `coreKeycloak.enabled` and `coreVault.enabled` to `false` for each part you bring yourself. Without them, Helm stops with an error that names the key. Installs with the built-in parts: remove `vault.address` and `config.vaultAddr` from your values; leave `postgres.credentialsSecret` empty or set to `<release>-core-postgres-meho`. Back up the database. Decide waiting approvals before the upgrade. Put at least one person in `MEHO-SA-Operators` (see the next row). Expect approvals for the three operations above. A sensor on `pfsense.diag.ping` reads `unknown`; use `net.ping` for sensors. Install the v0.45.0 CLI. A script that reads the `meho approvals list` table should use `--json`. Full list: the "Breaking changes" and "Steps after the upgrade" parts of the `[0.45.0]` CHANGELOG section. |
| **v0.45.0** | Every token call runs only `safe` operations at once (#3980): MCP, the CLI and REST, also with a person's own token, and every agent. `caution`, `dangerous` and `destructive` changes from a token call wait for approval; the park stamps `waits_because: token_call` on a `caution` change that waits only for this reason. In the web interface (the only path that sets `web_session`), `caution` still runs at once and `dangerous` now waits, like `destructive` and `requires_approval`. Agents' `dangerous` and `destructive` requests now wait for a person's approval instead of `deny` (`_SAFETY_DEFAULT` / `_SAFETY_CEILING`). Service principals keep their standing-grant rule. The approval group rules shipped in v0.44.0 (#5688): only a MEHO-SA-Operator or a tenant admin approves another person's `dangerous` or `destructive` change, and only a MEHO-SA-Operator approves their own. | **Before the upgrade**, put at least one person in `MEHO-SA-Operators` (see `docs-site/install/keycloak-realm.md`, "Who may approve their own changes"); a tenant admin cannot approve their own `dangerous` or `destructive` change. Expect more waiting requests from CLI, MCP and REST users: they approve in the console, or with `meho approvals approve` and a fresh approval sign-in (#3979, #5515). A person may approve their own token `caution` change with a console click (`approval_rule` `token_call_self_approval`). Scripts that run `caution` changes with a token now get `awaiting_approval`; move fixed automation to a service principal with a standing grant. No schema migration for this change. See [`codebase/approvals.md`](codebase/approvals.md). |
| **v0.45.0** | When a connector states the target versions its operations work on, MEHO runs an operation only on a target inside that range. MEHO checks this each time the operation runs. Outside the range, the call is refused with `unqualified_target_version`, and the error names the range and the target's version. For an operation from an API file, MEHO first looks for the same operation on the connector version that matches the target, and runs it there when it exists and is turned on. MEHO checks the range for operations from an API file and for multi-step operations. From v0.45.0 the VMware connectors state the target versions their multi-step operations work on, so MEHO now applies the check to them. A Sensor on a connector whose range does not include the target's version can read `unknown`. A scheduled job or another saved call on such a connector is refused. | **Before the upgrade**, list your Sensors with `meho sensor list --json` and check that each one uses the connector that matches its target's version. For example, use `vmware-rest-8.0` for a vCenter 8.0.x target and `vmware-rest-9.0` for a vCenter 9.0.x target. A Sensor cannot be changed, so delete a wrong one and create it again on the right connector. Check scheduled jobs and other saved calls the same way. See [Pick the connector version that matches the target](../docs-site/guides/sensors-quickstart.md#pick-the-connector-version-that-matches-the-target). |
| **v0.46.0** | The key of the params hashes and value fingerprints (audit rows, approval requests, secret moves) is a secret of its own: `PARAMS_HASH_KEY`, chart block `paramsHashKey`. With a built-in core part, the install makes it in the Secret `<release>-core-params-hash` (key `params_hash_key`) and keeps it on every upgrade, so a new database password keeps every hash. Without it, MEHO makes the key from `DATABASE_URL`. New audit hashes and fingerprints do not match the ones made with the key from `DATABASE_URL`. | **Built-in core:** nothing to do. **No built-in part:** store at least 32 random characters in a Kubernetes Secret and set `paramsHashKey.secretName` (and `paramsHashKey.secretKey` if the key name is not `params_hash_key`). A request that waits for approval while you set the key still matches its own params. To rotate the key later, follow "Rotating `PARAMS_HASH_KEY`" in [`codebase/approvals.md`](codebase/approvals.md). |
| **v0.46.0** | The chart sets `progressDeadlineSeconds` on the MEHO Deployment. The default is `1200` seconds (20 minutes). Before, Kubernetes used its own default of 600 seconds. That is shorter than the 15 minutes the startup probe allows for a first start. So a slow but healthy start was reported as a failed rollout. | Nothing is required. `kubectl rollout status` and Argo CD now wait up to 20 minutes before they report a failure. If you change `probes.startup`, keep `progressDeadlineSeconds` higher than `failureThreshold` × `periodSeconds`. |
| **v0.46.0** | The chart uses the `Recreate` update strategy (#5024). An install made with an older chart has `RollingUpdate` and a `rollingUpdate` block on its live Deployment, which Helm 4 server-side apply does not remove (#5962). | Nothing to do: a `pre-upgrade` Job removes the block first. A revision that already failed with `spec.strategy.rollingUpdate: Forbidden`: run `helm upgrade` again with the fixed chart, or see [Upgrade from a chart without a strategy](#upgrade-from-a-chart-without-a-strategy-5962). |
| **v0.46.0** | Fifteen schema migrations: the alembic head advances **`0137` → `0152`**. They only add tables, columns and one index; no existing row changes. `0139` adds the run state `uncertain`; a downgrade below `0139` turns every `uncertain` run into `failed`. On PostgreSQL, `0148` builds the keyword index `endpoint_descriptor_bm25_custom_idx`, and writes to `endpoint_descriptor` wait while it builds. The upgrade ends every approval request that still waits (`release_changed`). With the built-in Keycloak, `config.uiKeycloakClientId`, `checkRunner.clientId`, `keycloakAdmin.url` and `keycloakAdmin.clientId` must be empty or equal the chart's value, or the render stops with a sentence that names the key (#5936). The routes `POST /api/v1/retrieve/eval` and `POST /api/v1/retrieve/retire-checklist` and their CLI commands are removed (#6021). REST target and topology writes and grant writes on MCP and in the web interface are for people, and a tenant in a body or query follows the `Meho-Tenant` header rules (#5819, #5828, #5838, #5836). The built-in OpenBao uses the plain OpenBao image (#5945). An operation loaded from an API file runs only on a connector class that sets `accepts_ingested_operations = True` (default `False`; `True` on the generic connector, `ProfiledRestConnector` and the GitHub, Hetzner Robot, Harbor and Argo CD classes). On any other class MEHO refuses it with `ingested_ops_not_accepted` (#5830). | Back up the database, and decide waiting approval requests first. **Connector packages:** update every connector package before this version or together with it, to a package version that sets `accepts_ingested_operations = True` on each class that runs operations from an API file. Package authors set the flag, release the package, then the install updates. **Built-in Keycloak:** remove the four values from your values file, or set the value the render message names. Give `meho-admin` the `manage-realm` right once so the upgrade turns on recovery codes, or follow "Recovery codes on an older install" on the Keycloak realm page (#5938). **Machine logins** that wrote targets or topology over REST use `targets.register`, `targets.update`, `targets.remove` and `topology.*` through `call_operation`. **OpenShift:** set the UBI OpenBao image in `coreVault.image`. Install the 0.46.0 CLI. |
| **v0.47.0** | With the built-in Keycloak, the bootstrap Job keeps the approval sign-in flow `meho approval sign-in` and its binding to `meho-cli-approve` up to date on every upgrade (#6280). The realm file now gives `meho-admin` the realm-management role `manage-realm`; the Job stops with a message that names the role when it is missing. `/api/v1/health` shows the state of the approval sign-in in `approvals.sign_in` (`ok`, `flow_missing`, `not_bound`, `flow_differs`, `not_checked`), and `meho doctor` shows it in one line. | **Built-in Keycloak first started before v0.47.0 with the company login off:** give `meho-admin` `manage-realm` once before the upgrade ([upgrades page](../docs-site/install/upgrades.md#the-bootstrap-job-needs-manage-realm)). **Your own Keycloak:** give the backplane's Keycloak admin client `view-realm` so MEHO can read the flow. |
| **v0.47.0** | An approval sign-in carries its own level (#6281). `meho-cli-approve` signs in through the new login flow `meho approval sign-in level`; it gives `acr` `meho-approve` (level 2 in the realm attribute `acr.loa.map`). The realm stage, `meho admin keycloak bootstrap-clients` and `keycloak.authflow.ensure_approval_flow` make the flow, add the level name and bind the client; the earlier flow `meho approval sign-in` stays unused. New setting `APPROVAL_SIGN_IN_LEVEL` (chart `config.approvalSignInLevel`, `auto` / `off` / `observe` / `required`, default `auto`: required as soon as `approvals.sign_in.state` is `ok`, and also when the read of the realm fails; only logged while the realm surely does not give the level, or MEHO has no admin client or no right to read it); `/api/v1/health` shows it in `approvals.sign_in_level`, `sign_in_level_in_force` and `sign_in_level_warning`. `meho approvals approve` sends `acr_values=meho-approve`. A CLI of an earlier release keeps working: Keycloak gives the approval level also when the CLI does not ask for it. | **Built-in Keycloak:** nothing to do. With the company login on: once MEHO requires the level, a person with only a company account approves in the web interface. **Your own Keycloak:** add the level and the flow, turn off direct and device grant on `meho-cli-approve`, and check that `approvals.sign_in.state` is `ok` ([The approval level](../docs-site/install/keycloak-realm.md#the-approval-level)). |
| **v0.47.0** | `secret.move` waits for a person on every call. A standing grant or a run approval does not cover it: grant create and run approval requests refuse it, and an older grant row that names it does not clear the wait. `secret.handoff.import` writes only to a `vault:` place; a `to` of any other kind is refused before the handoff token is used. | An agent or a service login that moved secrets under a grant or a run approval now waits for a person on each move. Approve each move in the console or the CLI. No schema action. |
| **v0.47.0** | A new switch `AGENT_GRANT_REQUIRED` (`off`, `observe` or `on`; default `off`) decides what an agent may do when none of its grants matches a call. With `off`, nothing changes. With `on`, such a call is refused on every risk level, also `safe`, with the code `agent_no_grant`. With `observe`, nothing changes, and MEHO logs `agent_no_grant_would_deny` for each call that `on` would refuse. People, service accounts and runners are not changed. Migration `0155` gives every agent that exists at the upgrade one grant for every operation on every target (`auto-execute`), marked `meho:upgrade-read-everything` in the `CREATED_BY` column of `meho agent grant list`. Two kinds of agents get no such grant: a revoked agent, and an agent that already has a grant for every operation on every target (it keeps the grant it has). A grant never lets an operation above `safe` run alone, so every agent that gets this grant behaves exactly as before, also with `on`. An agent that was skipped because its grant for every operation on every target has an end date has no grant once that date passes; with `on`, MEHO then refuses all its calls. Before you set `on`, give such an agent a grant with no end date. With `observe` or `on`, `meho agent-principal register` and `meho agent create` ask for the agent's first grants (`--grants none`, `read-everything` or `read-targets`); the console forms and the REST and MCP calls ask too. An edit asks too when it points an agent definition at another agent that has no live grant yet: without a pick it is refused with 422 `starting_grants_required` (REST, MCP, `meho agent edit` and the console). | **Nothing to do** while the switch stays `off`. To narrow an existing agent, add the grants it needs, then remove its marked grant with `meho agent grant revoke <grant-id>`. Before you set `on` (with `extraEnv` in the chart values): run with `observe` for a while and check the logs for `agent_no_grant_would_deny`. When the switch goes `on`, a multi-step call of an agent that started to wait for approval while the switch was `off` is refused when a person approves it; the agent asks again. Scripts that register agents or create definitions need `--grants`. Scripts that edit a definition and change its `identity_ref` to an agent with no grant need `--grants` too with `meho agent edit`, or `starting_grants` in the body of `PATCH /api/v1/agents/{name}` and in the `meho_agents_edit` call. An agent registered after the upgrade with the switch `off` and no `--grants` gets no grant. Unless an admin adds one, it runs nothing when the switch goes `on`. The `observe` step finds each agent registered after the upgrade with no grant, when it makes a call: give each such agent a grant before you set `on`. See [Hosted agents](../docs-site/guides/hosted-agents.md#what-the-agent-may-do-with-no-grants). |
| **v0.47.0** | With `POLICY_CLASSIFICATION` on (Helm `config.policy.classification`, default off): when the install's policy file makes an operation always wait for approval, it now waits in every tenant. A tenant's entry can make more operations wait, but cannot set an install-wide "always wait" back. A tenant policy import or a single classification edit that tries it is refused, and the message names the install entry. A tenant entry stored before the upgrade that set such a wait back no longer has that effect (its category and labels still count). No schema migration. | **Nothing to do** while `POLICY_CLASSIFICATION` is off. Otherwise run `meho policy export` for each tenant: an entry with a `# Has no effect:` comment above it no longer ends the wait. Remove it from the file before the next import, or the import is refused. |
| **v0.47.0** | With `POLICY_CLASSIFICATION` on (Helm `config.policy.classification`, default off), the stricter of the install's and the tenant's policy counts. A risk level that the install's policy file sets is now a floor for every tenant: a tenant entry with a lower level no longer lowers it. A tenant's own "always wait" now holds also under a more specific install entry with `always_wait: false`. A tenant policy import with a lower risk level than a matching install entry is refused, and the message names the install entry. For a tenant entry stored before the upgrade with such a lower level, its level does not count for the operations that the install sets higher. A wide entry still counts for its other operations. No schema migration. | **Nothing to do** while `POLICY_CLASSIFICATION` is off. Otherwise run `meho policy export` for each tenant: each `# Has no effect:` comment says that the level of the entry below it "does not count for `<op>`". A wide entry still counts for its other operations, so do not remove its level: add a tenant entry for `<op>` of the connector that the comment names (and with the group, when the comment names one), with the install's level or higher, or leave `<op>` out of the match. Fix it before the next import, or the import is refused. Check also the operations where a tenant made something wait and the install's file has `always_wait: false`: they now wait. |
| **v0.47.0** | The convention text that an old migration stored is reworded: two texts named internal things (a private repository and the naming history of a lab). A new migration changes only a row that still holds an old text. | **Nothing to do.** A row that an admin edited is not touched. |
| **v0.47.0** | One rule for a ticket id (`work_ref`) at every door: calls, the `Meho-Work-Ref` header, the CLI flag `--work-ref`, and every REST and MCP search filter (audit, approvals, agent runs, runbook runs, scheduler and broadcast history). White space at both ends is removed. A blank value, a value with control or invisible characters (for example a line break, a tab or a zero-width space), and a value of more than 256 characters are refused. A blank search filter is refused on REST and in the `filter` of the broadcast tools. On the MCP tools `meho_approvals_list`, `meho_agents_list_runs`, `meho_scheduler_list` and `meho_runbook_list_runs`, a blank `work_ref` still means no filter. A refused value gets 400 (header), 422 (REST) or invalid params (MCP), with a message that names the rule and does not repeat the value. A search finds the cleaned id and also the exact text stored before the upgrade, if that text follows the rule. An old id that breaks the rule (for example with a tab) can no longer be used as a filter; such rows still show in a list without a filter. Stored ticket ids are not changed. | **Clients and agents** that send a ticket id with such characters, or a blank or too long id, must change it before the upgrade. Otherwise their calls and searches are refused. No schema migration for this change. |
| **v0.47.0** | When a system says that the login session ended, MEHO signs in again once. A connector can now say this also for an answer other than 401, for example a 403 with a body of its own (`is_session_expired`). MEHO sends the operation again only when that cannot change the product twice: a `safe` operation, or an operation from an API file that sent one request. A write from a hand-written connector, a multi-step operation and a call that ran after an approval are not sent again. The caller then gets `connector_auth_failed` that says the change may or may not have been made. The audit row shows `session_relogin`, `session_resent` and `session_relogin_status`. | **Nothing to do.** A connector without `is_session_expired` behaves as before. After a `connector_auth_failed` with the cause `session_ended_<status>_not_resent`, check on the system whether the change was made before you call again. Connector package authors: see [`docs/codebase/connector-packages.md`](codebase/connector-packages.md). |
| **v0.47.0** | In a tenant that has the announce gate on (`announce_gate_enabled`), a person is never asked for an announce claim. Agents, hosted agent runs, service logins and runner logins are asked as before: their `caution`-or-higher writes that would run at once need an active claim first, and a service login or a runner login, which cannot make a claim, is refused. A write that waits for approval is not asked. A claim counts only when it is trusted, not completed, and its TTL has not run out. The Broadcast page shows agent announcements only. The operation drawer `/ui/broadcast/event/{audit_id}` and the page filters `op_class`, `op_id` and `kind` are gone; operations are in the audit log. `active_only` keeps only trusted claims that are not completed and whose TTL has not run out. The target advisory lists only active agent claims, with `owner_sub` and `expires_at` (no `actor_sub`, no `op_id`). | **Nothing to do.** |
| **v0.47.0** | **Action needed (API clients).** Approving a request with `reveal_secret: true` that waits for approval runs nothing (#6034 / #6168). The approve answer says `dispatch_status: "waiting_for_requester"` and holds no value. MEHO stores no value. In `GET /api/v1/approvals/{id}/result`, `result` is `null` until the person who asked fetches the value. After the fetch, the stored result has `result: null`, `handle: null` and `extras.secret_value_withheld: true`. A client that reads the stored result gets no value. The person who asked fetches the value with `POST /api/v1/approvals/{id}/reveal` or `meho secret read --approval <id> --field <name>` (or "Show value" in the console). This works once, and only within 15 minutes of the approval. On MCP, with `MCP_REVEAL_FETCH` on (off by default), the person calls `call_operation` again with `approval_request_id`. | Change every client that waits for such an approval and then reads the stored result. After the approval, the person who asked calls `POST /api/v1/approvals/{id}/reveal` (or `meho secret read --approval <id> --field <name>`) once, within 15 minutes. A second fetch is refused with `409` and `reveal_already_used`, a late one with `reveal_window_passed`; then send the request again. No schema action. |
| **v0.47.0** | A new switch `POLICY_APPROVER_ROUTING` (Helm `config.policy.approverRouting`, default off) sends approvals to the login groups that the `routing` section of the policy file names. Migration `0167` adds two nullable columns to `approval_request`: `approver_roles` and `approver_rule`. No existing row changes; a request made before the upgrade keeps today's rule. With the switch on and `POLICY_CLASSIFICATION` off, a routing entry that matches on `category` fits nothing; `/ready` shows a note under `features.policy.notes`. | Nothing to do for the upgrade: the migration runs by itself. To use routing, add a `routing` section to the policy file, import it, and turn the switch on. Turn on `POLICY_CLASSIFICATION` too when an entry matches on `category`. See [`codebase/approvals.md`](codebase/approvals.md). |
| **v0.47.0** | The switch `POLICY_APPROVER_ROUTING` turns on two things: the routing of approvals and the `bindings` section of a tenant's policy file. A binding gives a login group one of the five group kinds, and so the approve flags of that kind. A tenant without stored bindings uses the shipped bindings (from `JWT_ROLE_GROUPS` and `JWT_SELF_APPROVER_GROUP`) only for a login without a tenant list, and only where they agree with the token: a shipped group alone never gives or takes the approve right. A stored binding is the tenant's own choice: there the group alone gives the flags of its kind. | **Nothing to do** while the switch is off. Before you turn it on, read the `bindings` that `meho policy export` shows. With tenant lists (`meho_tenants`), remove the shipped bindings from an exported file before you import it: after the import they are stored bindings and count for every login. See [`codebase/policy-bindings.md`](codebase/policy-bindings.md). |
| **v0.47.0** | **Action needed.** A runbook check step (`verify.type: operation_call`) runs with the identity of the caller who advances the run: its kind (person, agent or service login), client id, role and token. The check follows the token rule on every path, also from the web console: for a person, only a `safe` check runs at once, and a `caution` or higher check waits for approval. A `credential_read` check never runs at once. A step whose check waits or is refused fails, and the message says why. The audit row and any approval request of the check name the real caller. | An agent that advances runs needs a grant for the operation and the target of each check step. A service login needs its read scope for the target. A target that reads its login from a secret store per caller reads it as that caller, so that caller needs the right to read it. Check your runbook templates for check steps above `safe`: such a step waits for approval; approve it and retry the step (`meho runbook next --retry`). No schema action. |
| **v0.47.0** | Migration `0168` adds four columns that may be empty: `policy_rule` and `policy_version` on `audit_log` and on `approval_request`. They name the policy rule that matched a call and the version of the policy file. No existing row changes; rows made before the upgrade keep them empty. MEHO fills them only while `POLICY_ENGINE_SHADOW` (Helm `config.policy.engineShadow`, default off) is on. Then the rule is marked as one that did not decide the call: `(shadow)` on the audit row, `"decided": false` on the approval request. | **Nothing to do.** The migration runs by itself. |
| **v0.47.0** | Migration `0169` adds two columns that may be empty to `dispatch_trace`: `request_id` and `operator_sub`. No existing row changes. An older trace has neither and is found by time only. | **Nothing to do.** The migration runs by itself. |
| **v0.47.0** | Migration `0170` adds the column `targets.connection_changed_at`. Old rows get the value of `updated_at`. No other row changes. A probe no longer makes MEHO sign in to the target again. A secret that changed only in the secret store (Vault) is used after a failed login, or after a person sends the same `secret_ref` again. | **Nothing to do** for the upgrade: the migration runs by itself. After a secret changes in the store alone, send the `secret_ref` again: `meho targets update <name> --secret-ref <same path>`. |
| **v0.47.0** | **Action needed.** An entry in `MEHO_TARGET_SSRF_ALLOWLIST` (chart `config.targetSsrfAllowlist`) may end in a port: `host.name:8443`, `10.1.2.3:8443` or `[fd00::5]:8443`. It admits that host on that port only. An entry without a port admits every port. An entry whose port is not a number from 1 to 65535 (for example `name:abc` or `name:0`) stops target connections with an error that names the entry. For SSH, PostgreSQL, MSSQL and MongoDB targets MEHO dials the target's `port` field, or the default port when the field is empty. It does not dial a port written in the host. An entry with a port matches a target only when the target has its port set. | Check `MEHO_TARGET_SSRF_ALLOWLIST` before the upgrade: every port after a colon must be a number from 1 to 65535. A target of type SSH, PostgreSQL, MSSQL or MongoDB that has its port only in the host (for example `db-01:27018`) needs the port in its `port` field. |
| **v0.47.0** | The error text of a target secret MEHO cannot read changes. When Vault refuses to read a target's own `secret_ref`, the `connector_vault_forbidden` answer holds no `exception_message` and no "Vault said:" text, so it shows no Vault address. It says whether MEHO built the ref from the target name (`secret_ref_derived`), and for such a ref it advises a path MEHO may read plus `meho targets update <name> --secret-ref <path>`. A refused read of another Vault path on a target names that path (`refused_path`), not the target's ref. A refused read with no target (a `vault.*` operation) keeps `exception_message`. A probe (`POST /api/v1/targets/{name}/probe`, `meho targets probe`) of a target whose secret is missing or refused answers 422 with `target_secret_not_found` or `connector_vault_forbidden`; the `targets.probe` operation answers with the same `error_code` as a call. | **Nothing to do**, unless a script, a Sensor or an agent prompt reads `exception_message` or the "Vault said:" text of a target's Vault error: read `error_code`, `secret_ref`, `secret_ref_derived` and `refused_path` instead. A script that checks a probe for a 500 `fingerprint_failed` gets a 422 for these two cases. |
| **v0.47.0** | A secret path that a caller gives in a parameter (the Kubernetes secret writes, `secret_env` of the Linux script operation, `password_ref` of the AD password operation) and that Vault refuses to read now answers with the operation's own parameter error, not `connector_vault_forbidden`. For Kubernetes the answer is `vault_credentials_read_error`. A Vault answer for a second path now says "write" when Vault refused a write, and "read" otherwise. For a target whose `secret_ref` is the default path MEHO builds, the text no longer says the target has no `secret_ref`: it says the path is the default one. | **Nothing to do**, unless a script or an agent prompt waits for `connector_vault_forbidden` after a refused secret path in one of these parameters: read the operation's own error instead (for Kubernetes, `vault_credentials_read_error`). |
| **v0.47.0** | MEHO ships the "small team" policy file (`deploy/policy-profiles/small-team.yaml`). While no policy is imported for the whole install, MEHO uses this file as the install's policy. It changes no answer: every operation keeps its risk level, its approval rule and who may approve it. An install policy import (`--scope install`) that waits for a second admin during the upgrade, on an install without an imported install policy, stops at the approval with "The policy changed after this import was planned." No database migration. | Run that import again after the upgrade: `meho policy diff --scope install <file>`, then `meho policy import --scope install <file>`. A second admin approves it. Tenant imports are not affected. See [Start from the "small team" file](../docs-site/guides/policy-file.md). |
| **v0.47.0** | With `MCP_CLIENT_PER_TOOL_KIND` on, the account page of the web console shows "Your tools": each tool kind, its last use and a "Sign out this tool" button. The button ends the signed-in person's logins of that one tool in Keycloak. For this, MEHO's Keycloak admin client needs the realm-management role `manage-users`. Migration `0172` adds one index on `audit_log` (person and time); it changes no row. While the index is built, calls that write an audit row wait: about 3 seconds for 3.3 million rows in a test, longer on a larger audit log. | **Built-in Keycloak:** nothing to do; `meho-admin` already has `manage-users`. **Your own Keycloak:** give MEHO's Keycloak admin client `manage-users` before you turn the switch on. Without the role, the button shows an error that names it. See [The MCP clients of the AI tools](../docs-site/install/keycloak-realm.md#the-mcp-clients-of-the-ai-tools). |
| **v0.47.0** | With approval notifications on (`webPush.enabled: true`), MEHO now sends them (#6002). A browser that a person switched on before the upgrade gets its first message only after that person's next sign-in to the web console, or the next time they open the account page. Until then MEHO does not know their login groups for it. After that, a person whose last sign-in is more than 7 days old gets no message until they sign in again. | Ask the people who use notifications to sign in to the web console once after the upgrade. Allow MEHO to reach the push services of the browser makers: see [Push services for approval notifications](../docs-site/install/index.md#push-services-for-approval-notifications). |
| **v0.47.0** | The ticket id rule also covers the console: the ticket id search boxes of the agent runs, scheduler, audit and approvals pages, and the approvals "Approve group in order" window. A refused value now gets a 422 answer. The page then lists nothing and shows why the value was refused. A blank box still means no filter. | None. Operators who search with a ticket id that holds a tab, a line break, a zero-width space or more than 256 characters see the rule text and type the id again. |
| **v0.47.0** | **Action needed.** A person must approve each `harbor.robot.create` call. A standing grant or a run approval that names `harbor.robot.create` no longer covers it: after the upgrade, each call waits until a person approves it. | Tell the teams whose agents or runbooks make Harbor robots that each call now waits for a person. An agent must give `vault_target` with a path inside the tenant's Vault path (for example `vault:tenants/<tenant_id>/ci/harbor#secret`), so MEHO stores the robot secret in Vault. |
| **v0.47.0** | With `POLICY_APPROVER_ROUTING` on, the install's approver routing is a floor: a tenant's routing can only make it narrower. A person must be in the install's entry and in the tenant's entry. A tenant policy import with a wider routing entry is refused, and the message names the category and the install's groups. A wider tenant entry stored before the upgrade no longer widens anything. At the approve click MEHO also checks the install's current routing. A tenant may still give an operation another category for its own rules; the install's routing for the operation still applies, with the category that the install's file alone gives it. A call that started to wait while `POLICY_APPROVER_ROUTING` was off keeps the older rule after the switch is turned on, until it is decided or runs out. Migration `0173` adds two columns that may be empty: `approval_request.approver_category` and `approval_request.approver_install_category`. A request that already waits for routed approvers gets the empty text in both: MEHO does not know its category. At the click such a request is refused when an install entry that matches on `category` could fit it. | **Nothing to do** while `POLICY_APPROVER_ROUTING` is off. Otherwise run `meho policy diff --scope install` with the install's current file: each warning names a tenant entry that is wider. Fix those tenant files before their next import. Reject a request that waited before the upgrade and is refused for its unknown category, and start the call again. See [The install's routing is a floor](https://evoila.github.io/meho/latest/guides/policy-file/#the-installs-routing-is-a-floor). |
| **v0.47.0** | **Action needed.** The Keycloak connector has no built-in managed realm any more. A Keycloak target must name its realm in `extras.managed_realm`. Without it, MEHO refuses every operation on that target before any call to Keycloak, `meho targets probe` reports it, and a create or update of the target is refused with HTTP 422. The admin realm still defaults to `master`. | Before the upgrade, set the managed realm on every Keycloak target that names none: `meho targets update <name> --extra admin_realm=master --extra managed_realm=<realm>`. `--extra` replaces the whole `extras` map, so repeat every key you keep. Or set it in the console edit form ("Managed realm"). To find these targets, run `meho doctor`: it lists every Keycloak target MEHO refuses, in your tenant, or in every tenant for a platform admin. The same list is `GET /api/v1/targets/checks/keycloak-realm`. A realm is one plain name: no `/`, `\`, `?`, `#` or `%`, and no spaces around it. See [Keycloak targets need a managed realm](https://evoila.github.io/meho/latest/guides/targets-and-secrets/#keycloak-targets-need-a-managed-realm). |
| **v0.47.0** | A request for `keycloak.role_mapping.assign` or `keycloak.role_mapping.client.assign` that already waited for approval before this version does not run, in every realm. Its card holds no list of what the role gives. The refusal says: "This request was made before MEHO read what a role gives. Send it again." | Send such a request again after the upgrade. |
| **v0.47.0** | **Action needed (service logins and run approvals).** These Keycloak writes are changes of rights, in every realm: `keycloak.realm.create`, `keycloak.realm.update`, `keycloak.client.create`, `keycloak.client.update`, `keycloak.client_scope.create`, `keycloak.client_scope.protocol_mapper.update`, `keycloak.protocol_mapper.create`, `keycloak.user.create`, `keycloak.user.update`, `keycloak.user.enable`, `keycloak.user.reset_password`, `keycloak.user.required_actions.update`, `keycloak.user.credential.delete`, `keycloak.role_mapping.assign`, `keycloak.role_mapping.client.assign`, `keycloak.group.member.add`, `keycloak.group.update_attributes`, `keycloak.authflow.ensure_approval_flow`, `keycloak.authflow.ensure_approval_touch` and `keycloak.authflow.ensure_passkey_code_skip`. Another admin (a tenant admin or a platform admin) must approve each call. The requester never approves their own request, and a MEHO-SA-Operator who is not an admin cannot approve it. A standing grant, an older grant row and a run approval do not cover them, a new grant or run approval that names one of them is refused, and no operation setting turns their approval off: an edit that tries is refused, and an override row with approval off does not count. This holds for every operation that is registered as a change of rights. A request that waits for approval at the upgrade follows the new rule. An install with one admin cannot get these writes approved until it has a second admin. The approval card of `keycloak.client.update` and `keycloak.realm.update` shows the values now next to the new values, and the card of `keycloak.protocol_mapper.create` shows the client's mappers now and the new one. Secret fields stay hidden. What `preview_operation`, `meho_approvals_get` and `meho_approvals_list` give back to the caller for these three writes is behind the new switch `KEYCLOAK_RIGHTS_CHANGE_CARDS` (off by default). When `keycloak.group.member.add`, `keycloak.role_mapping.assign`, `keycloak.role_mapping.client.assign`, `keycloak.user.update`, `keycloak.user.credential.delete` or `keycloak.group.update_attributes` waits for approval, MEHO reads the realm name from Keycloak (`GET /admin/realms/{realm}`) to see whether the target is MEHO's own login realm. When that read fails, MEHO treats the realm as its own login realm, and the stricter approver rules of that realm apply. | A service account or an agent that ran these writes under a grant or a run approval now waits for a person on each call. Ask another admin to approve them in the console or the CLI. Remove grant rows that name them; they clear nothing. An install with one admin adds a second admin in Keycloak itself (in `MEHO-Admins` or `MEHO-Platform-Admins`) before it runs these writes. To give these tools the same cards, set the switch with Helm: `extraEnv: [{name: KEYCLOAK_RIGHTS_CHANGE_CARDS, value: "true"}]`. **Your own Keycloak:** give MEHO's Keycloak admin client the realm-management role `view-realm`, so it can read the realm. No schema action. |
| **v0.47.0** | After approval, the Keycloak user writes act on the user id that the approval card shows. They do not look the username up again. This covers 13 operations: `keycloak.user.disable`, `.enable`, `.reset_password`, `.logout`, `.delete`, `.update`, `.required_actions.update` and `.credential.delete`, `keycloak.role_mapping.assign`, `.client.assign` and `.client.remove`, and `keycloak.group.member.add` / `.remove`. The approved run is refused, and nothing is changed, when the card shows no stored username (the user could not be read when the request was made), or when the username stored in Keycloak now is not the one on the card (the user was renamed while the request waited). This holds for a request by id, by username, or by both. The results of these writes show the username that is stored in Keycloak. A request for one of these operations that waits for approval at the upgrade is refused when it runs, also one that was sent by id only: its card from before the upgrade does not show the stored username, or has no user id. For `keycloak.user.delete` this holds when its card shows no username or said that the user does not exist. | Send these requests again after the upgrade. Requests made after the upgrade are not affected by the upgrade. |
| **v0.47.0** | New switch `MCP_PROFILE_CONNECTOR_LISTS` (off): an MCP tool profile from `MCP_CONNECTOR_PROFILES` can limit a session to named connectors, and a login token with the `mcp_profile` claim works only at `/mcp?profile=<name>`. | None. To use it, see https://github.com/evoila/meho/blob/main/docs/codebase/mcp.md and `meho admin keycloak bootstrap-clients --mcp-profile`. |
| **v0.47.0** | MEHO hides more secret fields. Results, approval previews, audit rows, the call trace and the broadcast now show `[REDACTED:param_name]` in place of the value of these fields: names that end in `auth_key`, `priv_key`, `authentication_key`, `privacy_key`, `community_string`, `tacacs_key`, `radius_key`, `hmac_key`, `signing_key`, `store_key` or `application_key`, the names `pass_phrase` and `snmp_community`, and a `community` field in an SNMP place (next to an SNMP field, under an `snmp` key, or a name/value pair named `community`). Every spelling counts: `authKey`, `auth-key`, `AUTHKEY`, `snmpAuthKey`. A name that ends in `_ref` is hidden when the rest of it is such a name (`auth_key_ref`). | A caller that needs such a value reads it through its secret reference, not from the result. Check scripts that read one of these fields from a result: they now get the marker. A settings file that has one of the new names under a target's `extras` is now refused by the settings check: store the value in OpenBao and use `secret_ref`. A call that sends one of the new names now shows in the broadcast in its short summary form, without its params. |
| **v0.47.0** | A person's REST write of a target or of the topology graph made with a token (the `meho` CLI, scripts) waits for approval. `POST`, `PATCH` and `DELETE /api/v1/targets`, `POST /api/v1/topology/edges`, `POST /api/v1/topology/edges/bulk`, `DELETE /api/v1/topology/edges/{edge_id}` and `DELETE /api/v1/topology/nodes/{node_id}` answer 202 with the id of the approval request. Nothing is written until a person approves it. Only a person in the web console writes at once. | **Upgrade the `meho` CLI together with the backplane.** An older CLI reads the 202 answer as done and reports the write, but nothing is written yet. Tell CLI and script users that target and topology writes wait for approval: they approve them in the web interface or with `meho approvals approve`. `meho targets import` makes one approval request per row. |
| **v0.47.0** | A run approval never covers an operation that reads a credential (the `credential_read` class, for example `k8s.secret.read_to_ref`). Each call of such an operation waits for a person, the same as under a standing grant. This holds also for a run approval that a person approved before the upgrade: the entry stays on the list, and each of its calls waits. A new request that lists such an operation is accepted. The answer of the request, `meho approvals runs show` and `meho approvals runs approve` name the entry under `entries_that_wait` ("each call waits for a person"; for `vault.kv.read`, "each call with reveal_secret waits for a person"). A read that returns no secret value runs at once and gets no note. | An automation run that reads credentials waits for a person on each such call. Approve each call in the console or the CLI, or leave the operation out of the run. No schema action. |
| **v0.47.0** | An approved `secret.move` with a `vault-target:` side now checks that each Vault target is the one the approval showed. A request that waits for approval from before the upgrade does not show the target ids, so its approved run is refused and nothing is read or written. | Before the upgrade, approve or reject each waiting `secret.move` with a `vault-target:` side. After the upgrade, send a new request for each one that was refused. |
| **v0.48.0** | With `POLICY_CLASSIFICATION` on, a step of a multi-step operation now reads the category and labels of an override of its operation, like a direct call. This changes a step also while `POLICY_APPROVER_ROUTING` is off. With `POLICY_APPROVER_ROUTING` on too, a step waits for the same approvers as a direct call. The approval card, the "may approve" sign, the bell count and the push messages now use the install's current routing, as the approve click does. The audit row of an approval names the install entry that counted (`approver_floor`). A tenant policy import no longer refuses a wider routing entry in two cases, it warns instead: when an earlier entry of the same tenant fits each of its changes first, and when both connector patterns have a wildcard and differ. `meho policy export` of a tenant writes a `# Has no effect where wider:` comment above a routing entry that is wider than the install's. A request with routed approvers but no stored install category (it started to wait while `POLICY_CLASSIFICATION` was off, or an older build of main wrote it) counts as "category not known" while `POLICY_CLASSIFICATION` is on. No schema migration. | If `POLICY_CLASSIFICATION` is on, a step of a multi-step operation can now wait for approval, also while `POLICY_APPROVER_ROUTING` is off. Nothing else to do while `POLICY_APPROVER_ROUTING` is off. Otherwise reject a waiting request that the click now refuses because MEHO does not know its category, and start the call again. See [The install's routing is a floor](https://evoila.github.io/meho/latest/guides/policy-file/#the-installs-routing-is-a-floor). |
| **v0.48.0** | Before v0.47.0, a probe of an OpenBao server stored the product as `vault`. Since v0.47.0 the OpenBao connector serves only a target whose stored product is `openbao`. An OpenBao 2.x target probed before the upgrade matches no connector, and every `vault.*` call on it fails with `no_connector`, even though its detected version looks right. The error now says what to do. | Probe every OpenBao target again after the upgrade: `meho targets probe <name>`. The probe finds `openbao` and stores it, and calls work again. |
| **v0.48.0** | MEHO now says when a change of rights cannot be approved because the tenant has only one admin: the answer of the call says "This change needs a second admin to approve it. This tenant has only one admin." with a link to the guide. `meho doctor` shows a new line "second admin", a warning when the tenant has one admin. `/api/v1/health` and `meho_status` report the number in `approvals.rights_change_admins`. See https://evoila.github.io/meho/latest/guides/approvals-and-break-glass/#changes-of-rights-need-another-admin. | Run `meho doctor`. When the line "second admin" warns, add a second admin in Keycloak (in `MEHO-Admins` or `MEHO-Platform-Admins`). No schema action. |
| **v0.48.0** | New optional setting `VAULT_OIDC_ROLE_TENANTS` (through the chart's `extraEnv`): a comma-separated list of the tenant ids that may use the shared Vault login role `VAULT_OIDC_ROLE`. When it is set, a tenant that is not in the list and has no entry in `VAULT_OIDC_ROLE_BY_TENANT` gets a clear refusal, and MEHO tries no Vault login. A wrong entry stops MEHO from starting. | No action needed. The default is empty, and then nothing changes. To turn it on, set it to the ids of the tenants that use the shared role, then restart MEHO. Leave it empty on the built-in Vault of the chart. |

## Operational chart knobs

Non-obvious values you may need to set post-install. Full documentation for
each lives inline in
[`../deploy/charts/meho/values.yaml`](../deploy/charts/meho/values.yaml).

- **`config.targetSsrfAllowlist`** → `MEHO_TARGET_SSRF_ALLOWLIST`. The
  backplane refuses to register or dial a target whose host resolves to a
  non-public address (loopback, RFC 1918, link-local, cloud metadata). MEHO
  is on-prem, so a deploy managing LAN appliances **must** allowlist those
  ranges, e.g. `"10.0.0.0/8,192.168.0.0/16"`. Empty (`""`) keeps the guard
  fully on. A scoped opt-in is the intended posture, never a global
  off-switch. An entry can end in a port, e.g. `"harbor.lab.internal:8443"`
  or `"192.168.7.10:8443"`. Such an entry admits that host on that port
  only, when the target is created or changed and when it is dialed. A
  plain entry admits every port. Port entries do not cover corpus sources,
  secret hand-off or Kubernetes connections: for those, use a plain entry.
- **`netdiag.pingGroupRange`** → the `net.ipv4.ping_group_range` pod sysctl
  for unprivileged ICMP-echo ping. Default-off (empty) ships no sysctl:
  `net.trace` / `net.path_mtu` still work, but `net.ping` degrades
  gracefully to `{available: false, reason:
  icmp_echo_unprivileged_unavailable}`. Set (e.g. `"1001 1001"` to match
  the pod GID) **only after a security review**; on pre-1.29 clusters the
  sysctl is *unsafe* and needs a kubelet allowlist.
- **`netdiag.probeAllowlist`** → `MEHO_NETDIAG_PROBE_ALLOWLIST`. An
  *allow-only-what-is-listed* floor for the `net.*` diagnostics connector:
  the parsed set is the whole permitted probe space, so an empty value
  means **deny every probe** — the connector is inert until an operator
  opts a range in. A probe outside the list **fails the dispatch** with
  `connector_probe_refused`, whose message names this env var and the
  add-the-CIDR-or-hostname remediation; nothing is dialed, so it is not a
  reachability answer. A Sensor on such a probe therefore reads `unknown`
  (rolling up as `degraded`), never `critical` — so a narrowed or reverted
  allowlist shows up as "MEHO can't tell", not as a phantom outage
  (#2784). Widen the value here rather than reading the refusal as a down
  host; see `docs/codebase/connectors-net-diagnostics.md` for the full
  contract.
- **`metricsAuth.*`** → `METRICS_AUTH_TOKEN`. On by default: the chart
  makes the Secret `<release>-metrics-auth` with a random token on the first
  install and keeps it on upgrades. `/metrics` answers only a caller that
  sends the token as a bearer, and `/ready` shows its `features` block only
  to such a caller; the verdict and the checks on `/ready`, and `/healthz`,
  stay open, so the probes need no header. The chart's ServiceMonitor sends
  the token by itself. For your own scrape config, read the token from the
  Secret; for your own token, set `metricsAuth.existingSecret`. See
  `docs/codebase/metrics-ready-access.md`.
- **`webPush.*`** → `WEB_PUSH_ENABLED` and `WEB_PUSH_VAPID_PRIVATE_KEY`.
  Approval notifications in the browser. Off by default (`webPush.enabled:
  false`): no switch on the account page and no push key in use. With it on,
  a person can switch on "Notify me about approvals in this browser". With a
  built-in core part, the install makes the push key in
  `<release>-core-web-push`; without one, set `webPush.secretName` to your
  own Secret (key `vapid_private_key`), or the render stops. MEHO then
  needs outbound HTTPS to the push services of Apple, Google, Microsoft
  and Mozilla; the host names are in
  [Push services for approval notifications](../docs-site/install/index.md#push-services-for-approval-notifications).
  With `replicaCount` above 1, each copy keeps its own rate limit and its
  own order of the messages of one request, so a person may get more
  messages, and a result may in rare cases arrive before its first
  message. See `docs/codebase/ui.md`, "Approval notifications", and the
  user guide `docs-site/guides/phone-and-laptop.md`.
- **`API_DOCS_ENABLED`** (via `extraEnv`) — the API docs pages
  (`/openapi.json`, `/docs`, `/redoc`) are off unless this is `true`. They
  need no login, so turn them on only on an instance where that is fine.
- **`probes.startup`** — the first-boot startup probe (900s budget). Clear
  it to opt out on a fast cluster where op-catalog registration + fastembed
  preload finish inside the liveness `initialDelaySeconds`.
- **`extraVolumes` / `extraVolumeMounts` / `extraEnv`** — the internal-CA
  trust-bundle mount point (`SSL_CERT_FILE`) and any other operator env.
  Applied to **both** the backplane container and the migration container
  (the migration Job, or the `migrate` init container with the built-in
  PostgreSQL).
- **`sandboxMode.*`** — only for an instance that holds disposable test
  systems ([decision](decisions/sandbox-mode.md)). All three are read at
  boot only; no request can change them.
  - `sandboxMode.enabled` → `MEHO_SANDBOX_MODE` (default `false`). Turns
    sandbox mode on: a tenant admin may give a service principal a grant
    that also covers deletes (a delete grant). Fixed for the life of the
    database.
  - `sandboxMode.confirmHost` → `MEHO_SANDBOX_MODE_CONFIRM`. Must equal
    `ingress.host`, and that host needs a part that is exactly `sandbox`.
  - `sandboxMode.deleteGrantsFromApi` → `MEHO_SANDBOX_DELETE_GRANTS_FROM_API`
    (default `false`). Lets a tenant admin create a delete grant through
    REST and the CLI too, not only in the web console. Rendered only when
    `sandboxMode.enabled` is `true`.

## In-cluster webhook senders

MEHO accepts inbound events from external producers — Alertmanager,
Grafana, Harbor, VCF Operations, or any `generic-json` webhook — at the
JWT-less ingest endpoint `POST /api/v1/events/ingest/{source_slug}`
(#2881). Each producer is a registered `event_source` (#2880),
authenticated per-source against a Vault-custodied shared secret. This
section wires an **in-cluster** sender (one running in another namespace
of the same cluster) end to end. SaaS-origin senders and the
satellite-runner inbound listener are out of scope here — both reach the
endpoint through the ingress hostname of step 1.

### 1. Reach the endpoint — two paths

The backplane is internal-only; it is never publicly exposed. A sender
reaches the ingest endpoint one of two ways:

- **Ingress hostname (default).** Point the sender's webhook at
  `https://<ingress.host>/api/v1/events/ingest/<slug>` on the cluster's
  internal DNS. This needs **no** NetworkPolicy change — the chart's
  default-deny policy already admits the ingress-controller namespace,
  and the request arrives through the ingress like any other. Prefer this
  unless you have a reason not to round-trip through the ingress.
- **Direct to the Service (opt-in NetworkPolicy).** With
  `networkPolicy.enabled: true` (the default), tcp/8000 ingress is
  admitted **only** from the ingress-controller namespace, so a sender in
  another namespace cannot dial the Service directly. List its namespace
  in `networkPolicy.ingestAllowedNamespaces` to render an additional
  ingress rule admitting it, then point the webhook at the in-cluster
  Service URL
  `http://<release>.<meho-namespace>.svc.cluster.local:8000/api/v1/events/ingest/<slug>`
  (the `ClusterIP` Service is named after the Helm release and listens on
  `service.port`, default 8000). The knob is a list of namespace names;
  the rendered rule OR-s them:

  ```yaml
  networkPolicy:
    ingestAllowedNamespaces:
      - monitoring   # e.g. Alertmanager / Grafana
      - harbor
  ```

  Default empty — the backplane stays default-deny until you opt a
  namespace in. When `networkPolicy.enabled: false` (a mesh-level policy
  is enforced upstream) the knob is a no-op; add the equivalent admit
  rule to that policy instead. See
  [`codebase/devops.md`](codebase/devops.md#networkpolicy) for the
  rendered-rule detail.

### 2. Register the source + custody its secret

Register the source once with the CLI. The backplane writes the auth
secret to Vault under **your** operator identity and persists only the
derived path (`tenants/<tenant_id>/event-sources/<slug>`, KV-v2 field
`secret`) on the row — the value never lands in the database, a log line,
or an audit row.

```bash
# The secret is NEVER a flag — pipe it via stdin (or MEHO_EVENT_SOURCE_SECRET).
printf '%s' "$SIGNING_KEY" | meho event-source add alertmanager-prod \
  --name "Alertmanager (prod)" \
  --kind alertmanager \
  --auth-strategy hmac-sha256 \
  --secret-stdin
```

- `--kind` selects the producer family: `alertmanager` | `grafana` |
  `vcf-operations` | `harbor` | `generic-json`.
- `--auth-strategy` picks how the sender is authenticated — all three
  verify against the Vault secret:
  - `hmac-sha256` — the sender signs the raw body with the shared key.
    The generic scheme sends the hex signature in `X-Meho-Signature` and
    a unix timestamp in `X-Meho-Timestamp` (bound into the signature and
    gated by a 300 s replay window). A vendor with different header names
    (Grafana's `X-Grafana-Alerting-Signature`) overrides them via
    `--extras`, not a code change.
  - `static-header` — a fixed header (default `Authorization`) carries a
    shared token compared against the secret (Harbor).
  - `basic` — HTTP Basic; the non-secret username goes in
    `--extras '{"basic_username":"…"}'` and the password is the Vault
    secret (Alertmanager `http_config`).
- **Rotate** with `meho event-source update <slug> --secret-stdin` — a
  new KV-v2 version at the same path, read on the ingest path's next
  lookup, zero downtime. **Pause** with `--status paused` (rejected on
  the next request; a paused *or* missing source both return a uniform
  `404`).
- Per-source tuning rides on `--extras` (a JSON object): `max_body_bytes`
  (clamped ≤ 256 KiB), `rate_per_minute`, `replay_window_seconds`
  (≤ 3600), `require_timestamp`, and the `*_header` / `basic_username`
  names above.

Reading the secret on the ingest path needs a Vault client identity — the
same background-dispatch service principal the sensor check-runner uses
([`checkRunner.*`](#per-operator-wif-and-background-dispatch-2642)). With
none configured the Vault read fails and ingest fails closed (`503`).

### 3. Point the sender at the webhook

Configure the sender's webhook receiver at the URL from step 1 and its
auth material to match the strategy from step 2 (the same signing key /
token / password you custodied). On success the endpoint returns `202`
(accepted) or `200` (idempotent duplicate); a bad signature is `401`, an
oversize body `413`, a throttled burst `429`. The event lands one
`event_outbox` row that the drain + subscription matcher route to
`kind=event` scheduler triggers — see [`codebase/events.md`](codebase/events.md)
for the internal path.

## See also

- [`codebase/devops.md`](codebase/devops.md) — chart internals, migration
  Job, ESO wiring, `--set` install form.
- [`../deploy/values-examples/README.md`](../deploy/values-examples/README.md)
  — ESO patterns, auth onramp, trust bundle, `verify_tls`/CA-pin.
- [`acceptance/install.md`](acceptance/install.md) /
  [`acceptance/rollback.md`](acceptance/rollback.md) — the cold-deploy and
  rollback acceptance contracts.
- [`decisions/pgvector-superuser-prerequisite.md`](decisions/pgvector-superuser-prerequisite.md)
  — why the pgvector `CREATE EXTENSION` step is an operator prerequisite,
  not chart automation.
