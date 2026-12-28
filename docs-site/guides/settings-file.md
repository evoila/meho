# The settings file: export, import and history

MEHO keeps some settings of each tenant in its own database: the
policies, the conventions and the targets. The settings file
(`meho-settings.yaml`) puts these settings into one file. You can:

- **export** the file, for example to keep a copy or to move the
  settings to another MEHO,
- **import** a file, and first see a **preview** of every change,
- read the **history**: who changed what, and when.

The file never holds a secret. Passwords and keys stay in your secret
store.

The categories and classifications of operations are in a separate file:
see [The policy file](policy-file.md).

!!! note "Command line, web console and REST"

    You can use the file in three ways. They give the same results:

    - the command line: `meho settings export`, `meho settings import`
      and `meho settings history` (see the
      [CLI reference](../reference/cli.md)),
    - the **Settings file** page of the web console (see
      [Apply a file in the web console](#apply-a-file-in-the-web-console)),
    - the REST API, as shown on this page.

## Who may use it

Every call needs a login. Without a token MEHO answers `401`.

| Caller | Export | Preview and import | History |
|---|---|---|---|
| `tenant_admin` | their own tenant | a file with only their own tenant | the changes that touched only their own tenant |
| [platform admin](several-tenants.md#the-platform-admin-role) | every tenant, or one tenant with `?tenant_id=` | any file | every change |
| any other role | `403` | `403` | `403` |

Only a person can preview or import a file. An agent, a service or a
runner gets `403` with `human_principal_required`. So every change in
the history names a real person.

### Targets are changed in the web console

A file that adds or changes a target is applied only by a person in the
web console. This is the same rule as for the target API, where a call
with a token waits for approval. When you send such a file with a token
(the CLI, a script or an AI tool), MEHO saves nothing and answers `403`:

```json
{"detail": "A settings file that adds or changes targets is applied on the settings file page of the web console (/ui/settings). A call with a token cannot write targets at once."}
```

- The preview still works with a token. It shows the target changes.
- A file that changes no target still applies with a token. A target in
  the file that is the same as the stored one is no change.
- Two policies change only in the web console:
  `run_approval_target_kinds` turned on and `announce_gate_enabled`
  turned off. See
  [Approval policies change only in the web console](#approval-policies-change-only-in-the-web-console).
  The other policies and the conventions apply with a token.

Apply such a file on the **Settings file** page of the web console
(`/ui/settings`). See
[Apply a file in the web console](#apply-a-file-in-the-web-console).

To call the API from a shell, get a token with the CLI. The value is a
live login: do not log it or share it.

```bash
TOKEN=$(meho login --print-token https://meho.example.com)
```

## What is in the file

```yaml
apiVersion: meho.evoila.com/v1
kind: Settings
metadata:                      # written by export, ignored by import
  exportedAt: 2026-10-14T12:00:00Z
  exportedFrom: { mehoVersion: v0.45.0, migrationHead: "0140" }
spec:
  tenants:
    - id: <tenant-uuid>
      policies:
        announce_gate_enabled: false
        flight_recorder: { enabled: true, retention_days: 14, agent_readable: null }
        mail_recipient_allowlist: "@example.com"
        run_approval_target_kinds: false
        knowledge_wiki_collection: null
      conventions:
        - slug: change-window
          title: Change window
          body: Writes only between 20:00 and 06:00.
          kind: operational
          priority: 5
      targets:
        - name: <target-name>
          product: vsphere
          version: "8.0"
          host: <host>
          verify_tls: true
          secret_ref: null
          extras: {}
```

- `spec.tenants` holds one block per tenant. Each block has three
  parts:
    - `policies`: the tenant's switches, such as the flight recorder
      and the mail allow list. `null` means "use the default".
      `knowledge_wiki_collection` names the docs collection of the
      tenant's own wiki (see
      [Lessons in your own wiki](memory-and-knowledge.md#lessons-in-your-own-wiki)).
    - `conventions`: the tenant's conventions, one per `slug`.
    - `targets`: the tenant's targets, one per `name`. A target has the
      same fields as when you register it (see
      [Register targets and secrets](targets-and-secrets.md)).
- A target carries no password. `secret_ref` is only the **path** to
  the secret in your secret store, never its value. Export leaves
  `secret_ref` out when MEHO can work out the path from the target
  name.
- `metadata` is written by export and ignored by import. One
  exception: when the file comes from a newer MEHO than yours, the
  preview shows a warning. The import still runs.
- When a `tenant_admin` imports a file with only their own tenant, the
  tenant `id` may be left out.

### Approval policies change only in the web console

Two policies decide how far an approval reaches or whether a gate runs:

- `run_approval_target_kinds: true` lets one run approval cover a whole
  target kind, not only one target.
- `announce_gate_enabled: false` turns the announce gate off.

These two changes apply only for a person in the web console: apply the
file on the **Settings file** page (`/ui/settings`) and give a reason.
When you send such a
file with a token (the CLI, a script or an AI tool), MEHO answers `403`,
names each policy, and saves
nothing from the file, also not its other parts. This includes
`policies: null` when the gate is on, because it turns the gate off.

- The preview works with a token. It shows the change in `diff` and
  names it in `warnings`.
- The other direction (`run_approval_target_kinds: false`,
  `announce_gate_enabled: true`) applies with a token. It needs no reason.
- A value that is the same as the stored one is no change.
- The other policies apply with a token.

### What is never in the file

- Passwords, tokens and keys of any kind.
- The settings MEHO reads from environment variables when it starts.
- Who is in which Keycloak group, and the Keycloak realm setup. To
  move them to another install, see
  [Move the login setup](../install/move-login-setup.md).
- The settings of the machine or cluster: host names, IP addresses,
  certificates, storage and network setup.
- Fields that MEHO manages itself, such as ids and timestamps.

The file alone is not a full backup. To restore a whole MEHO you also
need the database backup, the backup of your secret store and the
Kubernetes Secrets the install made.

## Export

```bash
meho settings export --out meho-settings.yaml
```

The file at `--out` can be read only by you. Without `--out`, the
command prints the file. In the web console, click **Export** on the
**Settings file** page. With the REST API:

```bash
curl -H "Authorization: Bearer $TOKEN" \
  -o meho-settings.yaml \
  https://meho.example.com/api/v1/settings/export
```

- A `tenant_admin` gets their own tenant.
- A platform admin gets every tenant. Add `?tenant_id=<tenant-uuid>`
  to get one tenant.
- The same settings always give the same `spec`: tenants, conventions
  and targets come in a fixed order.

Before MEHO writes the file, it checks the stored settings for
anything that looks like a secret (for example a password in a
target's `extras`, or a key in a convention text). When it finds one,
export answers `409` with `settings_export_refused` and a `mistakes`
list. Each entry names the place, never the value. Move the secret
into your secret store, then export again.

## Import with a preview

Always run the preview first. It checks the file and shows every
change. It saves nothing.

```bash
meho settings import meho-settings.yaml --preview
```

Without `--preview`, the command shows the preview, asks for a yes, and
then applies the file. `--yes` skips the question. `--json` prints the
answer of the API as it is. The CLI calls with a token, so the rules of
[Targets are changed in the web console](#targets-are-changed-in-the-web-console)
hold for it. With the REST API:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/yaml" \
  --data-binary @meho-settings.yaml \
  "https://meho.example.com/api/v1/settings/import?preview=true"
```

The answer is JSON:

```json
{
  "preview": true,
  "ok": false,
  "mistakes": ["`spec.tenants[0].targets[3].host` is required."],
  "warnings": [],
  "diff": null,
  "applied": false,
  "revision_id": null,
  "failed": []
}
```

- `mistakes` lists every problem in the file at once. Each problem is
  one sentence that names the place in the file.
- When there are no mistakes, `ok` is `true` and `diff` shows the
  changes. `diff` has one part for each of `tenants`, `policies`,
  `conventions` and `targets`. Each part has three lists:
    - `added`: new items.
    - `changed`: the value before and after, only for the fields that
      change.
    - `not_in_file`: items that MEHO has but the file does not. This is
      for your information only. MEHO leaves them as they are.

When the preview looks right, send the same file without
`?preview=true`:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/yaml" \
  --data-binary @meho-settings.yaml \
  https://meho.example.com/api/v1/settings/import
```

What the import does:

- **It adds and updates. It never deletes.** An item that is in MEHO
  but not in the file stays as it is.
- A field in the file sets the value. A field not in the file keeps
  the stored value. A part not in the file (for example no `targets`)
  keeps that whole part as it is.
- It runs the same checks as the preview. With any mistake it answers
  `422` with the preview's answer and saves nothing.
- With a token, a file that adds or changes a target is refused with
  `403` and nothing is saved (see
  [Targets are changed in the web console](#targets-are-changed-in-the-web-console)).
- It saves each item through the same rules as the normal API for
  targets and conventions. When one item fails, MEHO saves the others.
  The failed items are in `failed`, and `ok` is then `false`.
- The answer's `diff` shows what really changed, and `revision_id` is
  the id of the new entry in the history.
- A file that changes nothing gives an empty `diff` and no new history
  entry.
- One audit row covers the whole import.

### Apply a file in the web console

The **Settings file** page of the web console (`/ui/settings`) runs the
same preview and import as the REST API. A person in the web console may
make every change of the file, also the ones that MEHO refuses with a
token: targets, `run_approval_target_kinds: true` and
`announce_gate_enabled: false`.

1. Open **Settings** in the side menu, then the tab **Settings file**.
2. Choose your `meho-settings.yaml` and click **Show preview**. MEHO
   shows every change of the file. When the file has mistakes, MEHO
   lists each one with its reason and offers no **Apply** button.
3. Read the preview. A change that MEHO accepts only from a person in
   the web console has its own note: the two policies, and each target
   that the file adds or changes. Warnings show also next to mistakes.
4. When the file turns the announce gate off (also with `policies: null`)
   or turns `run_approval_target_kinds` on, fill in the **Reason** field
   (at most 1024 characters). MEHO keeps the reason in the audit row.
   Without a reason, or with only blanks, MEHO refuses the file and saves
   nothing from it. Other changes need no reason.
5. Click **Apply**. MEHO checks the file again and saves it. The answer
   shows what really changed, and the id of the new entry in the
   history.

Who may use the page:

- A person with `tenant_admin`, for a file with only their own tenant.
- A [platform admin](several-tenants.md#the-platform-admin-role) who
  is a person, for any file.
- Everyone else gets `403`. An agent, a service or a runner login gets
  `human_principal_required`, and any other role gets
  `insufficient_role`.

MEHO saves the changes of an apply and its audit row together. When any
step of the apply fails, MEHO saves nothing, and the page shows an error,
not the result. The audit log then names only the attempt. When MEHO refuses the file (for example a file
for another tenant), the page shows the reason, and the audit log keeps
the refusal.

### What the checks refuse

- A file larger than 4 MiB (`413`). The file must be YAML in UTF-8.
  JSON works too, because JSON is valid YAML.
- Any field MEHO does not know, at every level, and a field that
  appears twice in the same block.
- Anything that looks like a secret: a private key, a token, or a
  field in a target's `extras` named like a password or a key, whatever
  its value. The check uses the same list of secret names that MEHO
  hides in results.
- A mask such as `********` or `<keep>`. A mask never means "keep the
  stored value": leave the field out instead.
- An `apiVersion` other than `meho.evoila.com/v1`.

MEHO never shows a refused value back. The sentence names only the
place in the file.

When a tenant in the file already has a secret-like value stored in
MEHO, the preview and the import stop and name that place. Fix the
target or convention through its normal API first, then import again.

## Check the conventions against the team rules

When your team writes its rules in one place (for example a wiki) and loads
them into MEHO with the settings file, a copy can drift: someone edits a
convention by hand in MEHO, or nobody imports a new rule. The drift check
shows this. It saves nothing.

Send a settings file with one tenant block that holds only `conventions`.
Each convention needs `kind: operational`. This can be the same file you
import.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/yaml" \
  --data-binary @team-rules-settings.yaml \
  https://meho.example.com/api/v1/settings/conventions-drift
```

The answer compares the file with the tenant's `operational`
conventions, the ones every agent session gets at start:

```json
{
  "ok": true,
  "in_sync": false,
  "mistakes": [],
  "added": [{"slug": "read-first", "value": {"slug": "read-first", "title": "Read first", "body": "...", "kind": "operational", "priority": 1}}],
  "changed": [{"slug": "change-window", "before": {"body": "..."}, "after": {"body": "..."}}],
  "only_in_meho": [{"slug": "old-rule"}]
}
```

- `added`: a rule in the file that MEHO does not have yet.
- `changed`: a rule that differs in MEHO, with only the fields that differ.
- `only_in_meho`: a convention in MEHO that the file does not have.
- `mistakes`: problems with the file, as in the preview. Then `ok` is
  `false`.
- `in_sync` is `true` only when nothing differs and there is no mistake.

To fix drift, a person imports the file (preview first). To keep a
convention that is only in MEHO, add it to your rules.

**Who may call:** a `tenant_admin` or a platform admin, for their own
tenant. A CI job can use a login that may run this check and nothing else:
a Keycloak service account whose token has the claim
`conventions_drift_only: true`. Such a login gets `403` on every other call,
also on the preview and the import. The job can fail when `in_sync` is not
`true`:

```bash
curl -sf -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/yaml" \
  --data-binary @team-rules-settings.yaml \
  https://meho.example.com/api/v1/settings/conventions-drift | jq -e '.in_sync'
```

## History

```bash
meho settings history
```

The **Settings file** page of the web console lists the newest 50
imports too. With the REST API:

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "https://meho.example.com/api/v1/settings/history?limit=50"
```

The answer lists the imports you may see, newest first. `limit` is
between 1 and 500; the default is 50. Each entry has:

- `ts`: when the import ran.
- `actor_sub`: who ran it. This is always a person.
- `diff`: what changed, with the values before and after.
- `audit_id`: the audit row of the import (see
  [Audit forensics](audit-forensics.md)).
- `file_sha256`, `api_version` and `exported_from`: which file was
  imported.

The history is append-only: MEHO never changes or deletes an entry.
