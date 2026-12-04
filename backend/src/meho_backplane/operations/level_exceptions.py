# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The built-in operations whose level may stay below the rule table for now.

The registration check leaves out a built-in operation whose level is below
the level the rule table gives (``_built_in_level_below_table`` in
:mod:`meho_backplane.operations.typed_register`). The two lists here are the
only exceptions. The project owner decided both on 4 December 2026 (comment
on issue #7301). Each list may only get shorter:
``tests/test_level_fit_exceptions.py`` fails on an entry that is no longer
needed and on a list that grows.

See ``docs/codebase/policy-classification.md``, "Registration checks the
level".
"""

from __future__ import annotations

from typing import Final

__all__ = ["MOVES_WITH_SWITCH", "NO_BLAST_RADIUS_PREVIEW_YET"]

#: The table gives ``destructive``, but the operation has no preview that
#: gives a blast-radius statement. MEHO refuses every ``destructive`` call
#: without one, so the operation would stop working. Until it gets that
#: preview, it registers at ``dangerous`` with ``requires_approval=True``,
#: and the check accepts exactly that. One follow-up per connector adds the
#: previews; each operation then moves to ``destructive`` and leaves this list.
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
        "bind9.record.add",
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
        "proxmox.api.get",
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
#: they have no approval mark. They keep today's level until the policy core
#: decides the answer by who calls.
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
