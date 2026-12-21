# Core secrets Job — the install makes the Secrets it needs (#4041)

## Overview

When a built-in part of the core is on (`corePostgres.enabled`,
`coreKeycloak.enabled` or `coreVault.enabled`), the Helm chart runs a
`secrets` Job before every install and every upgrade. The Job makes each
password and key the core needs, as a Kubernetes Secret named
`<release>-core-…`, **if the Secret is missing**. Nobody creates these
Secrets by hand.

What is true after the Job ran:

- Every Secret in the table below exists (or the operator's own Secret is
  used instead).
- An existing Secret is never changed. A second run, a `helm upgrade` or a
  `helm template | kubectl apply` keeps every value.
- No value appears in the Job's output, in the rendered chart or in the
  release record. The output holds Secret names and `created`, `kept` or
  `checked`.

With every built-in part off (bring-your-own), the chart renders none of the
new objects, so existing installs render byte for byte as before.

The chart points the backplane and the Ingress at these Secrets itself
(#4047, [devops.md](devops.md#wiring-the-built-in-core-to-the-backplane-templates_core-wiringtpl-4047)):
`DATABASE_URL` from `-core-postgres-meho`, the approval hand-off key from
`-core-approval-handoff` (on by default with a built-in part),
`PARAMS_HASH_KEY` (the key of the params hashes and value fingerprints,
[approvals.md](approvals.md)) from `-core-params-hash`, and the Ingress
certificate from `-core-tls`. With the built-in PostgreSQL on, the
database migration runs in the backplane pod, as its `migrate` init
container (#5233). `postgres.credentialsSecret` cannot name a Secret of
your own while `corePostgres.enabled` is on: the PostgreSQL pod sets the
`meho` password from `-core-postgres-meho` only, so the render stops.

## The Secrets

Names are `<release>-core-…`. "alnum 32" means 32 characters from
`[A-Za-z0-9]`. Fernet keys come from `cryptography`'s
`Fernet.generate_key()`.

| Secret | Keys | Format | Made when | Values key for your own Secret |
|---|---|---|---|---|
| `-core-postgres-superuser` | `password` | alnum 32 | `corePostgres.enabled` | `corePostgres.existingSecrets.superuser` |
| `-core-postgres-meho` | `password`, `url` | alnum 32; `postgresql+asyncpg://meho:<password>@<release>-postgres:5432/meho` (the owner login that runs the migrations) | `corePostgres.enabled` | none: `postgres.credentialsSecret` must stay empty or name this Secret (#4047) |
| `-core-postgres-meho-app` | `password`, `url` | alnum 32; `postgresql+asyncpg://meho_app:<password>@<release>-postgres:5432/meho` (the login of the running backplane; `meho` above runs the migrations) | `corePostgres.enabled` | `postgres.runtime.credentialsSecret` (must stay empty or name this Secret, see below) |
| `-core-postgres-keycloak` | `password` | alnum 32 | `corePostgres.enabled`, or `coreKeycloak.enabled` with your own PostgreSQL | `corePostgres.existingSecrets.keycloak` (not while `coreKeycloak.enabled` is on, see below); with your own PostgreSQL, `coreKeycloak.database.passwordSecret.name` |
| `-core-keycloak-bootstrap` | `client_id`, `client_secret` | alnum 32 | `coreKeycloak.enabled` | `coreKeycloak.existingSecrets.bootstrap` |
| `-core-keycloak-admin` | `client_secret` | alnum 32 | `coreKeycloak.enabled` | `keycloakAdmin.clientSecret.secretName` (not while `coreKeycloak.enabled` is on, see below) |
| `-core-ui-auth` | `session_encryption_key`, `client_secret` | Fernet; alnum 32 | `coreKeycloak.enabled` | `uiConsole.secretName` (not while `coreKeycloak.enabled` is on, see below) |
| `-core-check-runner` | `client_secret` | alnum 32 | `coreKeycloak.enabled` | `checkRunner.clientSecret.secretName` (not while `coreKeycloak.enabled` is on, see below) |
| `-core-approval-handoff` | `approval_handoff_encryption_key` | Fernet | any built-in part | `approvalHandoff.secretName` |
| `-core-params-hash` | `params_hash_key` | alnum 32 | any built-in part | `paramsHashKey.secretName` |
| `-core-web-push` | `vapid_private_key` | base64url of a raw 32-byte P-256 private key (the push key, docs/codebase/ui.md "Approval notifications") | any built-in part, with `webPush.enabled` | `webPush.secretName` |
| `-core-broadcast-auth` | `requirepass` | alnum 32 | any built-in part, with `broadcast.enabled` and `broadcast.auth.enabled` | `broadcast.auth.existingSecret` |
| `-core-tls` | `tls.crt`, `tls.key`, `ca.crt` | type `kubernetes.io/tls`; a CA and a certificate for `ingress.host` | any built-in part, with the Ingress and TLS on | `ingress.tls.secretName` |

One alphabet for every password avoids three kinds of bugs: Keycloak
expanding `$` in its settings, broken JSON, and URL escaping.

The first certificate (`-core-tls`) is an ECDSA P-256 certificate for
`ingress.host`, signed by a small CA made at the same time. The CA's private
key is thrown away after signing, so the CA can never sign a second
certificate. Both are valid for 825 days, the longest lifetime Apple
platforms accept for a TLS server certificate. The customer replaces the
pair with their own certificate by setting `ingress.tls.secretName`.

## The CA in a ConfigMap

A CA certificate is public, and many teams may not read Secrets. So while
the chart makes `-core-tls`, it also makes the ConfigMap
`<release>-core-ca` (`templates/core-ca-configmap.yaml`). The chart gives it
no `data`. A second hook Job, `<release>-core-ca-publish`, writes its two
keys after each install, upgrade and rollback:

- `ca.crt`: the CA certificate as PEM, or empty.
- `status`: one sentence that says why. It names the Secret, the host or a
  date, never certificate or key text. Examples:
  `published: the CA of the certificate for meho.example.com, valid until 2029-03-09`,
  `not published: Secret "meho-core-tls" has no "ca.crt". Hand out the CA of that certificate yourself.`

The ConfigMap holds the CA only while the certificate in `-core-tls` is one
that this CA signed directly for the host of the install. Else `ca.crt` is
empty and `status` says why. The rule is `publishable_ca` in `core/tls.py`.
It publishes only when all three hold:

1. `ca.crt` is exactly one PEM certificate.
2. It is self-signed, and it is not the server certificate itself (the
   first certificate of `tls.crt`). The library's check below lets one
   self-signed server certificate with `CA:FALSE` pass as its own root, so
   the rule refuses it by itself.
3. The `cryptography` library's server check of the first certificate of
   `tls.crt`, for `ingress.host`, with this CA as the only root, passes.
   This check also refuses a CA that may not sign certificates, an issuer
   with `CA:FALSE`, another CA, another host and an out-of-date
   certificate.

There is no other check and no chain building. The rule reads only the
first certificate of `tls.crt`, the one the server sends. So a customer's
certificate that one self-signed root signed directly passes, with that
root in `ca.crt`, and the root is published; with an intermediate CA in
between, `ca.crt` stays empty. The CA is parsed and written
again as PEM, so nothing else in `ca.crt`, such as a private key, gets in.
That is the shape `self_signed_tls` makes, also on older installs: their
first upgrade with this chart fills the ConfigMap.

The `ca-publish` Job (`core/ca_publish.py`):

- reads `-core-tls` once and takes only `tls.crt` and `ca.crt`, decoded to
  bytes, never to text. Other keys, such as a binary `keystore.p12`, are
  never read. A missing Secret, a missing key or unreadable data is a
  reason in `status`, not an error;
- sends one patch with two strings (`ca.crt`, `status`), never `null`.
  When the Secret cannot be read, or anything else fails before the write,
  it still sends that one patch: `ca.crt` empty and a `status` that says
  the CA could not be checked. When the write itself fails, the ConfigMap
  keeps its last value; the third command of the shim page shows a wrong
  file at once;
- always exits 0. An API error on the write (for example "not found" or
  "forbidden") is one log line. A CA it cannot publish never stops the
  release. An image older than the chart has no publish step: the Job then
  prints one line, ends with exit code 0 and leaves the ConfigMap as it is
  (empty after an upgrade from a chart before 0.50.0). Update the image
  tag, and a pinned digest, together with the chart. One limit stays: a
  hook pod that cannot start at all still stops Helm. Its pod is the one
  the `secrets` Job ran just before.

Its one right is `patch` on that ConfigMap, in a Role and a RoleBinding of
their own, `<release>-core-ca-publish` (`templates/core-ca-rbac.yaml`),
bound to the hook account. They are release objects, rendered with the
ConfigMap, so Helm makes and removes them together with it: on an upgrade
to your own TLS Secret, and on a rollback to a chart without the
ConfigMap. An install that runs no Helm hooks has no `status` and an
empty file.

The install fills the ConfigMap after an install, an upgrade and a
rollback. After a change of the Secret by hand, run `helm upgrade`. With
your own TLS Secret you hand out your own CA. The install makes no
ConfigMap, no `ca-publish` Job and no right for it. The ConfigMap is a
release object, not a hook, so Helm removes it on an upgrade to your own
TLS Secret, and makes it again on a rollback to a revision that makes
`-core-tls`. Its name is kept for the
install: `coreKeycloak.database.caBundle.configMapName` may not name it
while the chart makes `-core-tls`.

`meho-host certificate` of the single-server install puts the customer's
certificate into `-core-tls`. It then empties `ca.crt` of `meho-core-ca`
at once, with a `status` that names `/var/lib/meho/console-ca.crt`, but
only when Helm made that ConfigMap for the release `meho` in the namespace
`meho`; a ConfigMap of that name without these Helm marks keeps its data,
and the command prints one warning. The command never fills the ConfigMap.
The next update runs the `ca-publish` Job: it publishes the customer's
root when that root signed the server certificate directly, and keeps
`ca.crt` empty with an intermediate CA.

**Not made by this Job:**

- `-core-first-login` (the first admin's temporary passwords) and
  `-core-console-admin` (the console admin's user name and temporary
  password, keys `username` and `password`): the realm stage of the
  `bootstrap` Job (#4043).
- The `meho-backplane` client secret: Keycloak makes it at realm import, and
  it never leaves Keycloak.
- `-core-vault-unseal`, `-core-vault-init`, `-core-vault-snapshot`,
  `-core-vault-scheduler`: the `vault-init` Job (#4044,
  docs/codebase/core-vault-init.md).
- `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `MAIL_SMTP_PASSWORD`,
  `CORPUS_SERVICE_TOKEN`, `VCF_PAIF_OIDC_CLIENT_SECRET`: the operator gives
  them; they are never generated.
- `METRICS_AUTH_TOKEN`: the chart's own template
  `templates/metrics-auth-secret.yaml` makes `<release>-metrics-auth` on
  every install, built-in core or not (docs/codebase/metrics-ready-access.md).

## Use your own Secret

Put your Secret's name in the values key of the table. The Job then makes
nothing for that row. It only reads your Secret and checks that it holds
every key MEHO reads from it (for `uiConsole.secretName`, the keys named in
`uiConsole.clientSecretKey` and `uiConsole.sessionEncryptionKey`; but see
"With the built-in Keycloak" below). If a key is missing, or the Secret
does not exist, the install stops with one sentence that names the Secret
and the key, for example:

```text
core_secrets_failed: Secret "my-handoff" has no key "approval_handoff_encryption_key"; add the key, or clear approvalHandoff.secretName so the install makes its own Secret.
```

An empty values key, or one that holds the `<release>-core-…` name itself,
lets the install make the Secret. `ingress.tls.secretName` is never checked,
because cert-manager may create that Secret after the install.

**With the built-in Keycloak.** The Keycloak subchart reads its Secrets by
their `<release>-core-…` names only; it cannot read these parent values
keys. While `coreKeycloak.enabled` is on,
`corePostgres.existingSecrets.keycloak`,
`keycloakAdmin.clientSecret.secretName`, `uiConsole.secretName` and
`checkRunner.clientSecret.secretName` must stay empty or name the
`<release>-core-…` Secret. A custom name there would make the Keycloak pod
wait forever for a Secret that is never created, so `helm install` and
`helm upgrade` stop with one sentence that names the key and the expected
Secret (#4591). To use your own value for one of these Secrets, create it
with the `<release>-core-…` name before the install: the Job keeps a Secret
that exists. Only `coreKeycloak.existingSecrets.bootstrap` may name another
Secret, because the Keycloak subchart reads that key too.

**Built-in Keycloak on your own PostgreSQL.** With `corePostgres.enabled:
false` and `coreKeycloak.enabled: true`, Keycloak still needs a database and
a login role of its own. There are two ways, set under
`coreKeycloak.database` (the subchart's `values.yaml` describes every key):

- *Named in values.* Your database team makes the database and the role.
  Set `host`, and `passwordSecret.name` (and `key`, default `password`) for
  the role's password; `name` and `user` default to `keycloak`. The secrets
  Job checks that the Secret holds the key, and does not make it. The
  `key` is only for your own Secret: a made Secret (`passwordSecret.name`
  empty or `<release>-core-postgres-keycloak`) has only the key
  `password`, and the render stops when another key is named for it.
- *Made by the chart.* Set `create.enabled: true` and
  `create.adminSecret.name` (a Secret with the keys `username` and
  `password` of a login that may create a role and a database). Leave
  `passwordSecret.name` empty: the secrets Job makes
  `<release>-core-postgres-keycloak` as before. A `pre-install,pre-upgrade`
  hook Job (`<release>-keycloak-database`, weight `-25`, after the secrets
  Job and before the migration Job) creates the role and the database when
  they are missing, and sets the role's password to the one in that Secret.
  It is safe to run twice. The admin login is read only by this Job.

`sslMode` sets the TLS mode for Keycloak (`KC_DB_URL_PROPERTIES`) and for the
Job (`PGSSLMODE`). `verify-ca` and `verify-full` check the server's
certificate, so they need `caBundle.configMapName`: a ConfigMap with the CA
certificate (PEM). Both pods mount it read-only (Keycloak at
`/opt/keycloak/conf/database-ca/<key>`, the Job at
`/etc/meho/database-ca/<key>`). Keycloak gets the path as `sslrootcert` in
`KC_DB_URL_PROPERTIES`, because the JDBC driver's default TLS factory reads
a PEM file and does not use the Java truststore; the Job gets it as
`PGSSLROOTCERT`. `meho.coreKeycloakChecks` stops the render with a plain
sentence when the host is empty, when neither a password Secret nor
`create.enabled` is set, when `create.enabled` has no admin Secret, when a
made password Secret is read under another key than `password`, when a
verified TLS mode has no CA ConfigMap (or a CA ConfigMap has no verified
TLS mode), and when any of these keys is set while `corePostgres.enabled`
is on. The Keycloak
pod has no egress rule and the Job pod carries no backplane label, so the
backplane's `postgresCIDR` rule does not apply to them. A cluster-wide
default-deny egress policy outside the chart must allow both to reach the
database.

**With the built-in PostgreSQL.** The PostgreSQL pod mounts
`<release>-core-postgres-meho-app`, the login of the running backplane, by
that name only. While `corePostgres.enabled` is on,
`postgres.runtime.credentialsSecret` must stay empty or name that Secret;
another name would make the Job check your Secret instead of making the
core one, and the database pod would wait forever. The render stops with
one sentence that names the key and the expected Secret
(`meho.postgres.runtimeSecretName` in `templates/_helpers.tpl`).

## Key types and files

- `backend/src/meho_backplane/core/secrets.py` — the Job's program,
  `python -m meho_backplane.core.secrets`:
  - `Plan` (`make` and `check` entries) — read from `MEHO_CORE_SECRETS_PLAN`,
    which the chart renders. It holds names, kinds and hosts, never a value.
  - `build_data(entry)` — fresh values for one kind. The kind fixes the keys
    and their format.
  - `reconcile(plan, store)` — the rules below.
  - `KubernetesSecretStore` — `get` and `create` on Secrets through
    `kubernetes_asyncio`. Made Secrets carry only the label
    `meho.evoila.com/managed-by: core-bootstrap`.
- `backend/src/meho_backplane/core/tls.py` — `self_signed_tls(host)` and
  `publishable_ca(tls_crt, ca_crt, host)`.
- `backend/src/meho_backplane/core/ca_publish.py` — the `ca-publish` Job,
  `python -m meho_backplane.core.ca_publish`.
- `deploy/charts/meho/templates/core-ca-configmap.yaml` — the CA ConfigMap,
  with no `data`. When `meho.core.publishesCa` is true and `extraEnv` does not
  already set `CONSOLE_CA_FILE`, `deployment.yaml` mounts it optionally at
  `/var/run/meho/core-ca` (no `subPath`) and sets
  `CONSOLE_CA_FILE=/var/run/meho/core-ca/ca.crt` so first-start checks trust
  the chart's install CA alongside the system trust bundle (#8181).
- `deploy/charts/meho/templates/core-ca-publish-job.yaml` — the
  `ca-publish` Job.
- `deploy/charts/meho/templates/_core-secrets.tpl` — `meho.core.enabled`,
  `meho.core.makesTls`, `meho.core.publishesCa`, the hook account name, the
  CA ConfigMap name, the list of `<release>-core-*` names, and the plan.
- `deploy/charts/meho/templates/core-secrets-rbac.yaml` — the hook
  ServiceAccount, Role and RoleBinding.
- `deploy/charts/meho/templates/core-secrets-job.yaml` — the Job.

## Control flow

Helm order on `helm install`, `helm upgrade` and `helm rollback`:

| Weight | Object | Phases |
|---|---|---|
| -40 | ServiceAccount, Role, RoleBinding `<release>-core-bootstrap` | pre-install, pre-upgrade, post-install, post-upgrade |
| -30 | Job `<release>-core-secrets` | pre-install, pre-upgrade |
| -20 | the backplane ConfigMap (unchanged) | pre-install, pre-upgrade |
| -10 | migration Job, bring-your-own PostgreSQL only (unchanged) | pre-install, pre-upgrade |
| 0 | release resources (Deployment with the `migrate` init container when `corePostgres` is on, Services, the CA ConfigMap and the Role and RoleBinding `<release>-core-ca-publish`, …) | install, upgrade, rollback |
| -30, after the release | Job `<release>-core-ca-publish`, only while the chart makes `-core-tls` | post-install, post-upgrade, post-rollback |

The `ca-publish` Job runs only after Helm applied the release. So the CA
ConfigMap exists, and Helm has already refused a ConfigMap of that name
that it does not own. On a rollback the hook account and its Role are the
ones the earlier hooks made (Helm does not remove hook objects), and the
release Role `<release>-core-ca-publish` of the target revision is in
place, so the Job has its rights there too.

Rules of `reconcile`:

1. **Read everything first.** For each named Secret and each core Secret:
   one `get`. Any error other than "not found" stops the Job before anything
   is created. A read error is never treated as "absent".
2. **Check keys.** A named Secret that does not exist, or any Secret (named
   or an existing core Secret) that lacks a key MEHO reads, stops the Job
   with one sentence. Nothing is created.
3. **Make what is missing.** One `create` per missing core Secret. HTTP 409
   ("already exists") means kept. Any other create error stops the Job.

The Job uses `restartPolicy: Never` (the migration Job uses `OnFailure`):
with `OnFailure`, Kubernetes removes the pod once `backoffLimit` is reached,
and its log is the place that says what to fix. The container also sets
`terminationMessagePolicy: FallbackToLogsOnError`, so the sentence shows in
`kubectl describe pod`. `backoffLimit`, `ttlSecondsAfterFinished` and
`resources` come from `migrationJob.*`; the delete policy is the migration
Job's (`before-hook-creation,hook-succeeded`), so a failed Job stays for
`kubectl logs job/<release>-core-secrets`.

### Rights of the hook account

One namespaced Role, nothing cluster-wide:

- `create` on Secrets. Kubernetes cannot limit `create` to names; creating a
  name that exists fails with 409 and changes nothing, so an operator's
  Secret is never overwritten.
- `get` and `patch` only on the fifteen `<release>-core-*` names (the
  twelve above, and `-core-first-login`, `-core-console-admin` and `-core-ci-login`
  of the realm stage).
- `get` only on the Secrets the operator named in values, to check their
  keys.
- No `list`, no `watch`, no access to the chart's own ServiceAccount.

The `ca-publish` Job's one more right, `patch` on the ConfigMap
`<release>-core-ca`, is not in this Role: it is in the release Role
`<release>-core-ca-publish`, only while the chart makes `-core-tls`. No
`create` and no `delete`: Helm makes and removes that ConfigMap.

The ServiceAccount mounts no token by default. Only the Job pods set
`automountServiceAccountToken: true`. The `bootstrap` Job (#4043) uses the
same account. The `vault-init` Job (#4044) has its own account and Role
(docs/codebase/core-vault-init.md).

The Job pod does not carry the backplane's selector labels, because the
backplane NetworkPolicy allows no egress to the Kubernetes API.

### GitOps and other deploy paths

- No Helm template function (`randAlphaNum`, `lookup`) makes a value, so
  `helm template`, Argo CD and klipper-helm see the same render every time.
- No `argocd.argoproj.io` annotation. Argo CD maps the Helm hooks to PreSync
  and PostSync; the Job runs on every sync and changes nothing when nothing
  is missing.
- Made Secrets carry no chart labels, so Argo CD's label tracking cannot
  adopt, diff or prune them.
- Under `helm template | kubectl apply` the Job runs as a plain Job. Pods
  that read a made Secret wait in `CreateContainerConfigError` until it
  exists, then start.

### Uninstall and reinstall

Hook objects and Job-made Secrets are not part of the release, so
`helm uninstall` leaves them (the hook account too). A reinstall into the
same namespace keeps every value (409). Delete the Secrets and the data
volumes together, or neither: new passwords do not match old data.

## Dependencies

- `kubernetes_asyncio` (already in the backplane image) for the two API
  calls, `cryptography` for Fernet keys and the certificate, `pydantic` for
  the plan.
- The backplane image: the Job runs the same image as the Deployment
  (digest pin included), so the offline image list does not grow.

## Known issues and limits

- Rotation is out of scope. The layout does not block it: one Secret per
  user, one key per value. To rotate, write the new value and restart the
  pods that read it.
- `-core-broadcast-auth` is made, but Valkey and the backplane keep reading
  the subchart's own `<release>-broadcast-auth`; the wiring (#4047) left it
  out. A subchart cannot read the parent's `core*` values; only `global` or
  the `broadcast:` block reach it.
- The PostgreSQL subchart (#4039) must name its Service `<release>-postgres`;
  the made database URL points there.
- A kept `-core-tls` keeps the host it was made for. After a change of
  `ingress.host`, delete `<release>-core-tls` and run `helm upgrade`; the Job
  makes a new certificate (and a new CA, so give the CLI the new `ca.crt`
  from `<release>-core-ca`).
- A kept `-core-tls` without `ca.crt` stops the `secrets` Job before an
  upgrade. The `ca-publish` Job then does not run, so the ConfigMap keeps
  its old value until the Secret is fixed. The value is wrong only if
  `tls.crt` changed too; the check command of the shim page then fails.
- The kind CI job that installs the full core and checks every made Secret
  (#4051) does not exist yet.

## References

- Core design, section 3 "Secrets at install" (internal design note).
- `docs/codebase/approvals.md` — the approval hand-off key.
- `docs/codebase/devops.md` — chart layout and the migration Job.
- Kubernetes RBAC, "Referring to resources" (no `resourceNames` on
  `create`): https://kubernetes.io/docs/reference/access-authn-authz/rbac/
- Helm chart hooks (default delete policy, weights, tracking):
  https://helm.sh/docs/topics/charts_hooks/
- Apple's TLS server certificate rules (825 days):
  https://support.apple.com/en-us/103769
