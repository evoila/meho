<!--
  GENERATED FILE — do not edit by hand.
  Regenerate from backend/ with: uv run python scripts/generate_reference_docs.py
  The freshness gate in backend/tests/cross/test_reference_docs_drift.py fails CI when this page and the code disagree.
-->

# Azure and Entra ID risk levels

MEHO has 98 operations for the Microsoft cloud: 92 for Azure (`azure-arm-2026.10`) and 6 for Entra ID (`entra-graph-1.0`). 84 of them only read. The other 14 change something.

## How to read the tables

**Risk level** is the level of a call on a normal target. **Needs approval** is what MEHO's default policy does with a call of someone who may use the operation:

- **no**: the call runs at once.
- **yes, except in the web console**: a person signed in to the web console runs it at once. A call with a token and a call by an agent wait for approval.
- **yes**: the call waits for approval, also in the web console.
- **yes, on every call**: a person approves each call. Nothing that is set up in advance lets it run without that.

Except for **yes, on every call**, a person can allow calls in advance: a standing grant or a run approval for a service login, or agent rules in the policy file. An admin can also raise a level, so your install can be stricter than this page. See [Approvals](../can-do/approvals.md).

## Operations that change something

On a target that is [marked as high risk](../guides/targets-and-secrets.md#mark-a-target-as-high-risk), a change of rights and a new credential are `destructive`, so a person approves each call.

| Operation | Risk level | On a high-risk target | Needs approval |
| --- | --- | --- | --- |
| `azure.patching.assessment.start` | `caution` | `caution` | yes, except in the web console |
| `azure.network.dns.recordset.delete` | `destructive` | `destructive` | yes, on every call |
| `azure.network.dns.recordset.upsert` | `dangerous` | `dangerous` | yes, on every call |
| `azure.tag.update` | `dangerous` | `dangerous` | yes |
| `azure.migrate.assessment.create` | `caution` | `caution` | yes, except in the web console |
| `azure.migrate.group.create` | `dangerous` | `dangerous` | yes |
| `azure.migrate.group.update` | `dangerous` | `dangerous` | yes |
| `azure.migrate.import.start` | `dangerous` | `dangerous` | yes, on every call |
| `azure.migrate.aks_assessment.create` | `caution` | `caution` | yes, except in the web console |
| `azure.migrate.avs_assessment.create` | `caution` | `caution` | yes, except in the web console |
| `azure.migrate.sql_assessment.create` | `caution` | `caution` | yes, except in the web console |
| `azure.role.assignment.create` | `dangerous` | `destructive` | yes |
| `azure.role.assignment.delete` | `dangerous` | `destructive` | yes, on every call |
| `azure.storage.blob.link.create` | `dangerous` | `destructive` | yes, on every call |

## All Azure operations

| Group | Operation | Risk level | Needs approval |
| --- | --- | --- | --- |
| `account` | `azure.about` | `safe` | no |
| `account` | `azure.location.list` | `safe` | no |
| `account` | `azure.operation.status` | `safe` | no |
| `aks` | `azure.aks.cluster.list` | `safe` | no |
| `aks` | `azure.aks.cluster.show` | `safe` | no |
| `aks` | `azure.aks.nodepool.list` | `safe` | no |
| `aks` | `azure.aks.version.list` | `safe` | no |
| `arc` | `azure.arc.machine.list` | `safe` | no |
| `arc` | `azure.arc.machine.show` | `safe` | no |
| `arc` | `azure.patching.assessment.list` | `safe` | no |
| `arc` | `azure.patching.assessment.start` | `caution` | yes, except in the web console |
| `arc` | `azure.patching.installation.list` | `safe` | no |
| `automation` | `azure.automation.account.list` | `safe` | no |
| `automation` | `azure.automation.job.list` | `safe` | no |
| `automation` | `azure.automation.runbook.list` | `safe` | no |
| `automation` | `azure.automation.schedule.list` | `safe` | no |
| `avs` | `azure.avs.cluster.list` | `safe` | no |
| `avs` | `azure.avs.host.list` | `safe` | no |
| `avs` | `azure.avs.privatecloud.list` | `safe` | no |
| `avs` | `azure.avs.quota.show` | `safe` | no |
| `compute` | `azure.disk.list` | `safe` | no |
| `compute` | `azure.image.list` | `safe` | no |
| `compute` | `azure.vm.list` | `safe` | no |
| `compute` | `azure.vm.show` | `safe` | no |
| `compute` | `azure.vm.size.list` | `safe` | no |
| `compute` | `azure.vmss.list` | `safe` | no |
| `cost` | `azure.advisor.recommendation.list` | `safe` | no |
| `cost` | `azure.cost.budget.list` | `safe` | no |
| `cost` | `azure.cost.forecast` | `safe` | no |
| `cost` | `azure.cost.query` | `safe` | no |
| `cost` | `azure.price.list` | `safe` | no |
| `dns` | `azure.network.dns.recordset.delete` | `destructive` | yes, on every call |
| `dns` | `azure.network.dns.recordset.list` | `safe` | no |
| `dns` | `azure.network.dns.recordset.show` | `safe` | no |
| `dns` | `azure.network.dns.recordset.upsert` | `dangerous` | yes, on every call |
| `dns` | `azure.network.dns.zone.list` | `safe` | no |
| `inventory` | `azure.graph.query` | `safe` | no |
| `inventory` | `azure.inventory.aks.list` | `safe` | no |
| `inventory` | `azure.inventory.network.list` | `safe` | no |
| `inventory` | `azure.inventory.summary` | `safe` | no |
| `inventory` | `azure.inventory.vm.list` | `safe` | no |
| `inventory` | `azure.lock.list` | `safe` | no |
| `inventory` | `azure.resource.list` | `safe` | no |
| `inventory` | `azure.resource_group.list` | `safe` | no |
| `inventory` | `azure.subscription.list` | `safe` | no |
| `inventory` | `azure.tag.list` | `safe` | no |
| `inventory` | `azure.tag.update` | `dangerous` | yes |
| `migrate` | `azure.migrate.assessment.create` | `caution` | yes, except in the web console |
| `migrate` | `azure.migrate.assessment.list` | `safe` | no |
| `migrate` | `azure.migrate.assessment.machine.list` | `safe` | no |
| `migrate` | `azure.migrate.group.create` | `dangerous` | yes |
| `migrate` | `azure.migrate.group.list` | `safe` | no |
| `migrate` | `azure.migrate.group.update` | `dangerous` | yes |
| `migrate` | `azure.migrate.import.start` | `dangerous` | yes, on every call |
| `migrate` | `azure.migrate.job.list` | `safe` | no |
| `migrate` | `azure.migrate.machine.list` | `safe` | no |
| `migrate` | `azure.migrate.project.list` | `safe` | no |
| `migrate` | `azure.migrate.site.list` | `safe` | no |
| `migrate_assessment` | `azure.migrate.aks_assessment.create` | `caution` | yes, except in the web console |
| `migrate_assessment` | `azure.migrate.aks_assessment.show` | `safe` | no |
| `migrate_assessment` | `azure.migrate.avs_assessment.create` | `caution` | yes, except in the web console |
| `migrate_assessment` | `azure.migrate.avs_assessment.show` | `safe` | no |
| `migrate_assessment` | `azure.migrate.sql_assessment.create` | `caution` | yes, except in the web console |
| `migrate_assessment` | `azure.migrate.sql_assessment.show` | `safe` | no |
| `monitor` | `azure.vm.metric.list` | `safe` | no |
| `monitor` | `azure.vm.utilization.summary` | `safe` | no |
| `network` | `azure.network.expressroute.list` | `safe` | no |
| `network` | `azure.network.gateway.list` | `safe` | no |
| `network` | `azure.network.lb.list` | `safe` | no |
| `network` | `azure.network.nsg.list` | `safe` | no |
| `network` | `azure.network.nsg.show` | `safe` | no |
| `network` | `azure.network.privatedns.list` | `safe` | no |
| `network` | `azure.network.publicip.list` | `safe` | no |
| `network` | `azure.network.routetable.list` | `safe` | no |
| `network` | `azure.network.vnet.list` | `safe` | no |
| `network` | `azure.network.vnet.show` | `safe` | no |
| `security` | `azure.activity.list` | `safe` | no |
| `security` | `azure.policy.assignment.list` | `safe` | no |
| `security` | `azure.policy.compliance.summary` | `safe` | no |
| `security` | `azure.role.assignment.list` | `safe` | no |
| `security` | `azure.security.alert.list` | `safe` | no |
| `security` | `azure.security.control.list` | `safe` | no |
| `security` | `azure.security.plan.list` | `safe` | no |
| `security` | `azure.security.recommendation.list` | `safe` | no |
| `security` | `azure.security.score.list` | `safe` | no |
| `storage` | `azure.role.assignment.create` | `dangerous` | yes |
| `storage` | `azure.role.assignment.delete` | `dangerous` | yes, on every call |
| `storage` | `azure.storage.account.list` | `safe` | no |
| `storage` | `azure.storage.blob.link.create` | `dangerous` | yes, on every call |
| `storage` | `azure.storage.blob.list` | `safe` | no |
| `storage` | `azure.storage.blob.read` | `safe` | no |
| `storage` | `azure.storage.container.list` | `safe` | no |

## All Entra ID operations

| Group | Operation | Risk level | Needs approval |
| --- | --- | --- | --- |
| `directory` | `entra.about` | `safe` | no |
| `directory` | `entra.app.list` | `safe` | no |
| `directory` | `entra.group.list` | `safe` | no |
| `directory` | `entra.role.assignment.list` | `safe` | no |
| `directory` | `entra.service_principal.list` | `safe` | no |
| `directory` | `entra.user.list` | `safe` | no |
