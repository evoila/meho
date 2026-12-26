<!--
SPDX-License-Identifier: Apache-2.0
Copyright (c) 2026 evoila Group
-->

# Azure onboarding: the login, the roles, the Vault secret and the target

This page tells an operator how to connect one Azure subscription to MEHO.
When you are done, an agent can call `call_operation` with connector
`azure-arm-2026.10` on your target, and MEHO saves an audit row for every
call.

The code is in
[`backend/src/meho_backplane/connectors/azure/`](../../backend/src/meho_backplane/connectors/azure/).
The engineering page is
[`docs/codebase/connectors-azure.md`](../codebase/connectors-azure.md).

## What you get

The Azure connector has typed (hand-written) operations only. There is
nothing to ingest and nothing to review: the operations are stored when
MEHO starts.

The connector has operations in 15 groups. These three in the group
`account` are the ones to try first:

| Group | Operation | What it does |
| --- | --- | --- |
| `account` | `azure.about` | Reads the subscription, its tenant and cloud, and the login MEHO uses |
| `account` | `azure.location.list` | Lists the Azure regions of the subscription (a link to the stored result) |
| `account` | `azure.operation.status` | Reads the state of a long-running Azure operation once |

The other groups are `inventory`, `compute`, `network`, `dns`, `storage`,
`aks`, `arc`, `automation`, `avs`, `cost`, `migrate`,
`migrate_assessment`, `monitor` and `security`. To see their
operations, run `meho operation groups azure-arm-2026.10` and
`meho operation search azure-arm-2026.10 "<what you need>"`. The engineering
page describes every operation.

Most operations are reads (`safe`) and need no approval. The operations
below change something in Azure and need approval. The risk level of each one,
and when it waits, is on
[Azure and Entra ID risk levels](../../docs-site/reference/azure-risk-levels.md).

| Operation | What it does | What a repeated call does |
| --- | --- | --- |
| `azure.tag.update` | Changes the tags of one resource | sets the same tags again |
| `azure.patching.assessment.start` | Checks one Azure VM or Arc machine for missing updates now (it installs nothing) | starts one more check |
| `azure.migrate.import.start` | Imports a CSV file of servers into an Azure Migrate project (makes an import site and an import collector if they are missing) | uploads the same file only once: a tag on the import site records it, and a repeat follows the first import job |
| `azure.migrate.group.create` | Makes a group of machines in a project and can add machines | makes no second group: the name is yours |
| `azure.migrate.group.update` | Adds machines to a group or takes them out | adding a machine that is in the group, or removing one that is not, changes nothing |
| `azure.migrate.assessment.create` | Makes an Azure VM assessment of a group | makes no second assessment: a same-named one with the same settings is followed, one with other settings is refused |
| `azure.migrate.avs_assessment.create` | Makes an Azure VMware Solution assessment of a group | the same |
| `azure.migrate.sql_assessment.create` | Makes an Azure SQL assessment of a group (needs data from the Azure Migrate appliance) | the same |
| `azure.migrate.aks_assessment.create` | Makes an AKS assessment of the web apps of a group (needs data from the Azure Migrate appliance) | the same |
| `azure.network.dns.recordset.upsert` | Creates or changes a record set of a public DNS zone | without `etag` it only creates, so Azure refuses the second call; with an old `etag` it changes nothing |
| `azure.network.dns.recordset.delete` | Deletes one record set. Azure keeps no copy | deletes nothing and says `already_absent` |
| `azure.storage.blob.link.create` | Makes a download link for one file and stores it in Vault | makes a second link; the first one works until it expires |
| `azure.role.assignment.create` | Gives a login a blob data role on a storage account or container | makes no second assignment |
| `azure.role.assignment.delete` | Takes that role away | finds nothing to take away and changes nothing |

If a step did not finish, the answer says so. Read the state first
(`azure.migrate.job.list`, `azure.migrate.group.list`,
`azure.migrate.assessment.list`, the `show` operation of the other assessment
kinds or `azure.operation.status`) before you send
the call again.

Each file of `azure.migrate.import.start` keeps one tag on the import site.
Azure allows at most 50 tags on a resource. When the site is full, MEHO
removes its own tags of import jobs that ended at least a day ago, oldest
first, to make room. When there is still no room, the call stops and uploads
nothing. Then send the call again a day after the earlier jobs ended, use
another `site` name, or remove tags that are not needed (MEHO's own tags
start with `meho-csv-`).

One target is one subscription. For two subscriptions, make two targets.
They may share one login.

## Step 1: make the login

MEHO logs in to Microsoft Entra ID as a service principal (an app login)
with a client secret. Make one with the Azure CLI. You need the role
`User Access Administrator` (or higher) on the subscription.

```bash
az ad sp create-for-rbac \
  --name meho-reader \
  --role Reader \
  --scopes /subscriptions/00000000-0000-0000-0000-000000000000
```

Use your own subscription ID in `--scopes`. The answer looks like this:

```json
{
  "appId": "<client id>",
  "displayName": "meho-reader",
  "password": "<client secret>",
  "tenant": "<tenant id>"
}
```

Azure shows `password` only once. Put it in Vault right away (step 3).

Microsoft warns that `create-for-rbac` can change an existing app with the
same display name. Pick a name that is not used yet.

## Step 2: give the login its roles

| What MEHO does | Role | Scope |
| --- | --- | --- |
| most reads, also `azure.about`, `azure.location.list`, `azure.operation.status` | `Reader` | the subscription |
| cost reads (`azure.cost.query`, `azure.cost.forecast`, `azure.cost.budget.list`) | `Reader` or `Cost Management Reader`; the billing account must also let the subscription see costs (the error names the setting) | the subscription |
| blob list and file read (`azure.storage.blob.list`, `azure.storage.blob.read`) | `Storage Blob Data Reader` (`Reader` alone gives no access to files) | the storage account or the container |
| `azure.tag.update` (only if you use it) | a role that may write tags, for example `Tag Contributor` | the resources to tag |
| `azure.patching.assessment.start` (only if you use it) | a role that may check a machine for updates, for example `Virtual Machine Contributor` for a VM | the machines |
| the DNS writes (`azure.network.dns.recordset.upsert`, `azure.network.dns.recordset.delete`; only if you use them) | `DNS Zone Contributor` | the resource group of the DNS zone |
| `azure.storage.blob.link.create` (only if you use it) | `Storage Blob Data Reader` or `Storage Blob Delegator` | the storage account |
| the role writes (`azure.role.assignment.create`, `azure.role.assignment.delete`; only if you use them) | `User Access Administrator` or `Role Based Access Control Administrator` | the storage account or the container |
| the Migrate writes (`azure.migrate.import.start`, `azure.migrate.group.create`, `azure.migrate.group.update` and the four operations that make an assessment; only if you use them) | `Azure Migrate Decide and Plan Expert`; the import also needs the right to make an import site and write its tags | the resource group of the Migrate project |

The command in step 1 already gives `Reader` on the subscription. Never
give the login `Contributor` or `Owner` for reads. The engineering page
names the role of each operation family.

## Step 3: put the secret in Vault

The secret holds three keys. MEHO reads it with the caller's own Vault
identity, so the Vault policy must let your operators read this path (see
[`connector-vault-policy.md`](connector-vault-policy.md)).

```bash
vault kv put -mount=secret azure/example-subscription \
  tenant_id="<tenant id>" \
  client_id="<client id>" \
  client_secret="<client secret>"
```

| Key | Value |
| --- | --- |
| `tenant_id` | `tenant` from step 1, a GUID |
| `client_id` | `appId` from step 1, a GUID |
| `client_secret` | `password` from step 1 |

MEHO never writes the client secret or the access token into audit rows,
logs, traces or stored results.

## Step 4: add the target

```yaml
targets:
  - name: example-subscription
    product: azure
    host: management.azure.com
    port: 443
    secret_ref: azure/example-subscription
    auth_model: shared_service_account
    extras:
      subscription_id: 00000000-0000-0000-0000-000000000000
      tenant_id: 11111111-1111-1111-1111-111111111111
      cloud: AzureCloud
```

| Field | Value |
| --- | --- |
| `host` | the Resource Manager host of the cloud: `management.azure.com` for the public cloud |
| `extras.subscription_id` | required: the subscription ID |
| `extras.tenant_id` | optional: when set, it must equal `tenant_id` in the secret |
| `extras.cloud` | optional: `AzureCloud` (default), `AzureUSGovernment` or `AzureChinaCloud` |

No cloud is proven on a real tenant yet. The first live proof uses
`AzureCloud`. MEHO sends the token only to the Resource Manager host of the
target's cloud, over https on port 443 with the certificate checked. Any
other host or port fails before the login.

```bash
meho targets import example-subscription.yaml
meho targets probe example-subscription --json
```

The probe reads the subscription. A good answer has `reachable: true`,
vendor `microsoft`, product `azure`, and the subscription ID, tenant ID,
cloud and state in `extras`.

One login often sees several subscriptions. To make a target for each of
them, list the ones that have no target yet. The command uses the login of
an existing target:

```bash
meho targets discover azure --seed-target example-subscription --import-yaml > subscriptions.yaml
# check the file, then:
meho targets import subscriptions.yaml
```

## Step 5: check it end to end

From the CLI:

```bash
meho operation call azure-arm-2026.10 azure.about --target example-subscription
meho operation call azure-arm-2026.10 azure.location.list --target example-subscription
```

`azure.location.list` returns a link to the stored result (a result
handle), because Azure has more than 50 regions. Read the rows with:

```bash
meho operation result-query <handle_id> --where "geography = Germany"
```

From an agent, use the same path:

```text
call_operation(connector_id="azure-arm-2026.10", op_id="azure.about",
               target="example-subscription", params={})
```

`target` is the target **name**, not its ID. Then check the audit:

```bash
meho audit query --target example-subscription
```

Every call has an audit row, saved before the answer returns, with the
agent session ID. A caller without permission for the target is refused
before MEHO calls Azure, and the audit shows the refusal.

## When something fails

| Error | Meaning | What to do |
| --- | --- | --- |
| `connector_auth_failed` with `AADSTS7000215` | the client secret is wrong | write the right secret to Vault; no restart is needed |
| `connector_auth_failed` with `AADSTS7000222` | the client secret has run out | make a new secret (`az ad sp credential reset --id <client id>`) and write it to Vault |
| `connector_error`, `AzureForbiddenError` | the login has no role on the subscription | give it `Reader` on the subscription (step 2) |
| `AzureTargetConfigError` | the target is wrong (host, port, GUID or cloud) | fix the field the message names |
| `AzureSecretShapeError` | a secret key is missing or not a GUID | fix the key the message names |
| `connector_error`, `AzureThrottledError` | Azure is throttling | wait the time the message names |

## References

- Create Azure service principals with the Azure CLI:
  <https://learn.microsoft.com/en-us/cli/azure/azure-cli-sp-tutorial-1>
- Azure built-in roles:
  <https://learn.microsoft.com/en-us/azure/role-based-access-control/built-in-roles>
- [`targets-yaml.md`](targets-yaml.md), [`connector-vault-policy.md`](connector-vault-policy.md),
  [`mcp-client-setup.md`](mcp-client-setup.md)
