# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The built-in operations whose level may stay below the rule table.

The registration check leaves out a built-in operation whose level is below
the level the rule table gives (``_built_in_level_below_table`` in
:mod:`meho_backplane.operations.typed_register`). The lists here are the
only exceptions:

* :data:`AS_ON_MAIN` names every built-in operation that is below the table
  in the release that brought the check, with exactly the level and the
  approval mark it has there. Each one keeps exactly these; any other level
  or mark below the table leaves it out.
* :data:`NO_BLAST_RADIUS_PREVIEW_YET` and :data:`MOVES_WITH_SWITCH`: the
  project owner decided both on 4 December 2026 (comment on issue #7301).

Each list may only get shorter: ``tests/test_level_fit_exceptions.py`` fails
on an entry that stays above or at the table, and on a list that grows.

See ``docs/codebase/policy-classification.md``, "Registration checks the
level".
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

__all__ = ["AS_ON_MAIN", "MOVES_WITH_SWITCH", "NO_BLAST_RADIUS_PREVIEW_YET"]

#: Every built-in operation below the table, with the level and the approval
#: mark it keeps: ``op_id -> (level, requires_approval)``. An operation
#: leaves this list when its level or its approval mark moves up.
AS_ON_MAIN: Final[Mapping[str, tuple[str, bool]]] = MappingProxyType(
    {
        # argocd-api-3.x
        "argocd.app.delete": ("dangerous", True),
        "argocd.app.rollback": ("dangerous", True),
        "argocd.app.set": ("dangerous", True),
        "argocd.app.sync": ("dangerous", True),
        "argocd.appproject.create": ("dangerous", True),
        "argocd.appproject.update": ("dangerous", True),
        # azure-arm-2026.10
        "azure.migrate.group.create": ("caution", True),
        "azure.migrate.group.update": ("caution", True),
        "azure.migrate.import.start": ("caution", True),
        "azure.network.dns.recordset.upsert": ("dangerous", True),
        "azure.role.assignment.delete": ("dangerous", True),
        "azure.storage.blob.link.create": ("dangerous", True),
        "azure.tag.update": ("caution", True),
        # bind9-ssh-9.x
        "bind9.config.apply_file": ("dangerous", True),
        "bind9.config.apply_views": ("dangerous", True),
        "bind9.config.reload": ("caution", False),
        # freeipa-jsonrpc-4.x
        "freeipa.automember.condition.add": ("caution", True),
        "freeipa.automember.rule.create": ("caution", True),
        "freeipa.group.create": ("caution", True),
        "freeipa.group.member.add": ("caution", True),
        "freeipa.hbacrule.create": ("caution", True),
        "freeipa.hbacrule.disable": ("caution", True),
        "freeipa.hbacrule.host.add": ("caution", True),
        "freeipa.hbacrule.service.add": ("caution", True),
        "freeipa.hbacrule.user.add": ("caution", True),
        "freeipa.host.delete": ("dangerous", True),
        "freeipa.hostgroup.create": ("caution", True),
        "freeipa.hostgroup.delete": ("dangerous", True),
        "freeipa.hostgroup.member.add": ("caution", True),
        "freeipa.pwpolicy.set": ("caution", True),
        "freeipa.role.delete": ("dangerous", True),
        "freeipa.sudocmd.create": ("caution", True),
        "freeipa.sudorule.command.add": ("caution", True),
        "freeipa.sudorule.create": ("caution", True),
        "freeipa.sudorule.host.add": ("caution", True),
        "freeipa.sudorule.user.add": ("caution", True),
        "freeipa.user.create": ("caution", True),
        "freeipa.user.delete": ("dangerous", True),
        "freeipa.user.disable": ("caution", True),
        "freeipa.user.password_expiry.set": ("caution", True),
        # gcloud-rest-1.0
        "gcloud.iam.service_accounts.binding.remove": ("dangerous", True),
        "gcloud.iam.service_accounts.create": ("caution", True),
        "gcloud.iam.workload_identity_pools.create": ("caution", True),
        "gcloud.iam.workload_identity_pools.delete": ("dangerous", True),
        "gcloud.iam.workload_identity_pools.providers.update_keys": ("dangerous", True),
        "gcloud.storage.buckets.update_settings": ("caution", True),
        # gh-rest-3
        "gh.composite.issue_comment": ("safe", False),
        "gh.composite.issue_create": ("safe", False),
        "gh.composite.project_item_add": ("safe", False),
        "gh.composite.project_item_set_field": ("safe", False),
        "gh.composite.repo_create": ("caution", True),
        "gh.composite.sub_issue_add": ("safe", False),
        "gh.composite.sub_issue_move": ("safe", False),
        # harbor-rest-2.x
        "harbor.artifact.copy": ("caution", True),
        "harbor.project.create": ("caution", True),
        "harbor.robot.create": ("caution", True),
        # hyperv-ssh-2022.x
        "hyperv.checkpoints.delete": ("dangerous", True),
        "hyperv.checkpoints.revert": ("dangerous", True),
        "hyperv.power.stop": ("caution", False),
        # k8s-1.x
        "k8s.annotate": ("caution", True),
        "k8s.apply": ("dangerous", True),
        "k8s.cordon": ("caution", True),
        "k8s.cronjob.run": ("caution", True),
        "k8s.delete": ("dangerous", True),
        "k8s.exec": ("dangerous", True),
        "k8s.job.create": ("dangerous", True),
        "k8s.label": ("caution", True),
        "k8s.meho.release.info": ("caution", True),
        "k8s.rollout.restart": ("caution", True),
        "k8s.scale": ("caution", True),
        "k8s.secret.read_to_ref": ("caution", True),
        "k8s.secret.update": ("dangerous", True),
        # keycloak-admin-26.x
        "keycloak.authflow.ensure_approval_flow": ("caution", True),
        "keycloak.authflow.ensure_approval_touch": ("caution", True),
        "keycloak.authflow.ensure_passkey_code_skip": ("caution", True),
        "keycloak.client.update": ("dangerous", True),
        "keycloak.client_scope.create": ("caution", True),
        "keycloak.client_scope.protocol_mapper.update": ("dangerous", True),
        "keycloak.realm.update": ("caution", True),
        "keycloak.user.check_login": ("caution", True),
        "keycloak.user.credential.delete": ("dangerous", True),
        "keycloak.user.logout": ("caution", True),
        "keycloak.user.required_actions.update": ("dangerous", True),
        "keycloak.user.reset_password": ("dangerous", True),
        "keycloak.user.update": ("caution", True),
        # linux-ssh-1.x
        "linux.file.write": ("dangerous", True),
        "linux.firewall.confirm": ("caution", True),
        "linux.firewall.load": ("dangerous", True),
        "linux.http.head": ("caution", True),
        "linux.script.run": ("dangerous", True),
        "linux.service.control": ("caution", False),
        "linux.sysctl.write": ("dangerous", True),
        # msad-ssh-2022.x
        "msad.computer.delete": ("dangerous", True),
        "msad.computer.join-prestage": ("caution", False),
        "msad.computer.unjoin": ("caution", False),
        "msad.domain.machine-account-quota.set": ("caution", True),
        "msad.domain.password-policy.set": ("caution", True),
        "msad.group.add-member": ("caution", True),
        "msad.group.create": ("caution", True),
        "msad.group.delete": ("dangerous", True),
        "msad.group.remove-member": ("caution", True),
        "msad.ou.grant-create-child": ("caution", True),
        "msad.ou.revoke-create-child": ("caution", True),
        "msad.user.create": ("caution", False),
        "msad.user.delete": ("dangerous", True),
        "msad.user.disable": ("caution", False),
        "msad.user.enable": ("caution", False),
        "msad.user.set-password": ("caution", True),
        # mssql-tds-2022.x
        "mssql.backup.database": ("caution", False),
        "mssql.backup.restore": ("dangerous", True),
        "mssql.databases.drop": ("dangerous", True),
        # pfsense-ssh-2.7
        "pfsense.diag.ping": ("caution", True),
        "pfsense.openvpn.csc.sync": ("caution", True),
        "pfsense.openvpn.user.delete": ("dangerous", True),
        "pfsense.route.static.add": ("caution", False),
        "pfsense.user.disable": ("dangerous", True),
        # phpipam-rest-1.x
        "phpipam.address.release": ("dangerous", True),
        # policy-registry-1.x
        "policy.apply": ("dangerous", True),
        "policy.classify": ("dangerous", True),
        # proxmox-api-8.x
        "proxmox.api.write": ("dangerous", True),
        # rabbitmq-management-3.x
        "rabbitmq.request": ("safe", False),
        # rke2-ssh-1.x
        "rke2.node.config.update": ("dangerous", True),
        "rke2.token.rotate": ("dangerous", True),
        # secret-broker-1.x
        "secret.handoff.import": ("dangerous", True),
        "secret.move": ("dangerous", True),
        # spaces-records-1.x
        "spaces.import": ("caution", True),
        "spaces.member.disable": ("caution", True),
        "spaces.reassign": ("caution", True),
        "spaces.unassign": ("caution", True),
        # targets-registry-1.x
        "targets.probe": ("safe", False),
        "targets.register": ("caution", True),
        "targets.remove": ("dangerous", True),
        "targets.update": ("caution", True),
        # tools-admin-1.x
        "tools.sign_out": ("caution", True),
        # topology-graph-1.x
        "topology.annotate": ("caution", False),
        "topology.bulk_import": ("caution", False),
        "topology.create_node": ("caution", False),
        "topology.delete_node": ("caution", False),
        "topology.unannotate": ("caution", False),
        # vault-1.x
        "vault.auth.approle.delete": ("dangerous", True),
        "vault.auth.jwt.role.write": ("dangerous", True),
        "vault.auth.userpass.delete": ("dangerous", True),
        "vault.auth.userpass.disable": ("dangerous", True),
        "vault.auth.userpass.update_password": ("dangerous", True),
        "vault.auth.userpass.write": ("dangerous", True),
        "vault.identity.entity.write": ("dangerous", True),
        "vault.identity.entity_alias.write": ("dangerous", True),
        "vault.identity.group.delete": ("dangerous", True),
        "vault.identity.group.write": ("dangerous", True),
        "vault.identity.oidc.key.delete": ("dangerous", True),
        "vault.identity.oidc.role.delete": ("dangerous", True),
        "vault.kv.delete": ("dangerous", True),
        "vault.kv.folder.delete": ("dangerous", True),
        "vault.kv.generate": ("caution", True),
        "vault.kv.patch": ("caution", True),
        "vault.kv.put": ("caution", True),
        "vault.kv.read": ("safe", False),
        "vault.sys.policy.delete": ("dangerous", True),
        "vault.sys.policy.write": ("dangerous", True),
        "vault.token.create_and_store": ("dangerous", True),
        "vault.token.revoke_accessor": ("dangerous", True),
        "vault.token.role.write": ("dangerous", True),
        # windns-ssh-2016.x
        "windns.forwarder.set": ("caution", True),
        "windns.zone.set": ("caution", True),
        # winsrv-ssh-2022.x
        "winsrv.feature.remove": ("dangerous", True),
        "winsrv.localuser.create": ("caution", False),
        "winsrv.localuser.delete": ("dangerous", True),
        "winsrv.localuser.set": ("caution", False),
        "winsrv.power.shutdown": ("dangerous", True),
        "winsrv.service.restart": ("caution", False),
        "winsrv.service.stop": ("caution", False),
        "winsrv.storage.disk.format": ("caution", False),
        "winsrv.storage.iscsi.connect": ("caution", True),
        "winsrv.time.set": ("caution", True),
        # wsfc-ssh-2022.x
        "wsfc.cluster.test": ("caution", False),
        "wsfc.groups.move": ("caution", False),
        "wsfc.nodes.evict": ("dangerous", True),
        "wsfc.nodes.pause": ("caution", False),
        "wsfc.nodes.resume": ("caution", False),
        "wsfc.witness.set": ("caution", True),
    }
)

#: The table gives ``destructive``, but the operation has no preview that
#: gives a blast-radius statement. MEHO refuses every ``destructive`` call
#: without one, so the operation would stop working. While it has no such
#: preview, it may register at ``dangerous`` with ``requires_approval=True``,
#: and the check accepts exactly that. When a connector gets the previews,
#: each operation moves to ``destructive`` and leaves this list.
NO_BLAST_RADIUS_PREVIEW_YET: Final[frozenset[str]] = frozenset(
    {
        # argocd-api-3.x
        "argocd.app.delete",
        "argocd.app.rollback",
        "argocd.app.set",
        "argocd.app.sync",
        "argocd.appproject.create",
        "argocd.appproject.update",
        # azure-arm-2026.10
        "azure.migrate.import.start",
        "azure.network.dns.recordset.upsert",
        "azure.role.assignment.delete",
        "azure.storage.blob.link.create",
        # bind9-ssh-9.x
        "bind9.config.apply_file",
        "bind9.config.apply_views",
        # freeipa-jsonrpc-4.x
        "freeipa.host.delete",
        "freeipa.hostgroup.delete",
        "freeipa.pwpolicy.set",
        "freeipa.role.delete",
        "freeipa.user.delete",
        "freeipa.user.disable",
        "freeipa.user.password_expiry.set",
        # gcloud-rest-1.0
        "gcloud.iam.service_accounts.binding.remove",
        "gcloud.iam.workload_identity_pools.delete",
        "gcloud.iam.workload_identity_pools.providers.update_keys",
        "gcloud.storage.buckets.update_settings",
        # gh-rest-3
        "gh.composite.sub_issue_move",
        # harbor-rest-2.x
        "harbor.artifact.copy",
        "harbor.robot.create",
        # hyperv-ssh-2022.x
        "hyperv.checkpoints.delete",
        "hyperv.checkpoints.revert",
        # k8s-1.x
        "k8s.apply",
        "k8s.cronjob.run",
        "k8s.delete",
        "k8s.exec",
        "k8s.job.create",
        "k8s.secret.read_to_ref",
        "k8s.secret.update",
        # keycloak-admin-26.x
        "keycloak.authflow.ensure_approval_touch",
        "keycloak.client.update",
        "keycloak.client_scope.protocol_mapper.update",
        "keycloak.realm.update",
        "keycloak.user.credential.delete",
        "keycloak.user.required_actions.update",
        "keycloak.user.reset_password",
        # linux-ssh-1.x
        "linux.file.write",
        "linux.firewall.confirm",
        "linux.firewall.load",
        "linux.script.run",
        "linux.service.control",
        "linux.sysctl.write",
        # msad-ssh-2022.x
        "msad.computer.delete",
        "msad.computer.unjoin",
        "msad.domain.password-policy.set",
        "msad.group.delete",
        "msad.group.remove-member",
        "msad.user.delete",
        "msad.user.disable",
        "msad.user.set-password",
        # mssql-tds-2022.x
        "mssql.backup.database",
        "mssql.backup.restore",
        "mssql.databases.drop",
        # pfsense-ssh-2.7
        "pfsense.openvpn.user.delete",
        "pfsense.route.static.add",
        "pfsense.user.disable",
        # phpipam-rest-1.x
        "phpipam.address.release",
        # policy-registry-1.x
        "policy.apply",
        "policy.classify",
        # proxmox-api-8.x
        "proxmox.api.write",
        # rke2-ssh-1.x
        "rke2.node.config.update",
        "rke2.token.rotate",
        # secret-broker-1.x
        "secret.handoff.import",
        "secret.move",
        # spaces-records-1.x
        "spaces.import",
        "spaces.member.disable",
        # targets-registry-1.x
        "targets.remove",
        "targets.update",
        # topology-graph-1.x
        "topology.annotate",
        "topology.bulk_import",
        "topology.create_node",
        "topology.delete_node",
        "topology.unannotate",
        # vault-1.x
        "vault.auth.approle.delete",
        "vault.auth.jwt.role.write",
        "vault.auth.userpass.delete",
        "vault.auth.userpass.disable",
        "vault.auth.userpass.update_password",
        "vault.auth.userpass.write",
        "vault.identity.entity.write",
        "vault.identity.entity_alias.write",
        "vault.identity.group.delete",
        "vault.identity.group.write",
        "vault.identity.oidc.key.delete",
        "vault.identity.oidc.role.delete",
        "vault.kv.delete",
        "vault.kv.folder.delete",
        "vault.kv.generate",
        "vault.kv.patch",
        "vault.kv.put",
        "vault.sys.policy.delete",
        "vault.sys.policy.write",
        "vault.token.create_and_store",
        "vault.token.revoke_accessor",
        "vault.token.role.write",
        # winsrv-ssh-2022.x
        "winsrv.feature.remove",
        "winsrv.localuser.delete",
        "winsrv.localuser.set",
        "winsrv.power.shutdown",
        "winsrv.service.stop",
        "winsrv.storage.disk.format",
        "winsrv.time.set",
        # wsfc-ssh-2022.x
        "wsfc.nodes.evict",
        "wsfc.witness.set",
    }
)

#: The table gives a higher level that would make these calls wait, and
#: they have no approval mark. Each one keeps its level and mark of
#: :data:`AS_ON_MAIN` while the policy core does not decide the answer by
#: who calls.
MOVES_WITH_SWITCH: Final[frozenset[str]] = frozenset(
    {
        "gh.composite.issue_comment",
        "gh.composite.issue_create",
        "gh.composite.project_item_add",
        "gh.composite.project_item_set_field",
        "gh.composite.sub_issue_add",
        "rabbitmq.request",
        "targets.probe",
        "vault.kv.read",
    }
)
