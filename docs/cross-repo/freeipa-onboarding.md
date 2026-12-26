<!--
SPDX-License-Identifier: Apache-2.0
Copyright (c) 2026 evoila Group
-->

# FreeIPA onboarding: the IPA user, the CA, the target

This page tells an operator how to connect one Red Hat Identity Management
(FreeIPA) server to MEHO. When you are done, an agent can call
`call_operation` with connector `freeipa-jsonrpc-4.x` on your target, and
MEHO saves an audit row for every call.

The two steps people get wrong most often:

- **The host name.** FreeIPA refuses every request whose `Referer` header
  does not name the server's own host name. If the target's `host` is an IP
  address or an alias, set `tls_server_name` to the server's host name.
- **The password expiry.** A password set by an admin runs out at once. Set
  a password expiry date in the future for MEHO's IPA user, or the login
  fails with `password-expired`.

The code is in
[`backend/src/meho_backplane/connectors/freeipa/`](../../backend/src/meho_backplane/connectors/freeipa/).
The engineering page is
[`docs/codebase/connectors-freeipa.md`](../codebase/connectors-freeipa.md).

## What you get

Forty-three operations, stored when MEHO starts. Nothing to ingest.
Seventeen read. Twenty-six change hosts and host groups, users, groups and
roles, sudo rules, access rules and password policies, and each of them
waits until a person approves it. All are `dangerous`, so by default an
Operator, an Admin or a Platform Admin may approve, also their own request.
An agent never approves. See
[who may approve](../../docs-site/guides/approvals-and-break-glass.md#who-may-approve).

- `freeipa.about`: the server version, the API version, and the IPA user
  MEHO logs in as.
- Hosts and host groups: `freeipa.host.list` (also the hosts of one host
  group), `freeipa.host.show`, `freeipa.hostgroup.list`,
  `freeipa.hostgroup.show`.
- Users, groups, roles and password policy: `freeipa.user.list`,
  `freeipa.user.show`, `freeipa.group.list`, `freeipa.group.show`,
  `freeipa.role.list`, `freeipa.role.show`, `freeipa.pwpolicy.show`.
- Sudo and access rules: `freeipa.sudorule.list`, `freeipa.sudorule.show`,
  `freeipa.hbacrule.list`, `freeipa.hbacrule.show`, and `freeipa.hbac.test`
  (may this user use this service on this host?).

Changes of hosts and host groups:

- `freeipa.host.create`: add a host with a one-time join password. MEHO
  writes the password straight to Vault, and the answer holds only where it
  is. The new machine then joins with it once. See "Add a new machine with a
  one-time join password" below.
- `freeipa.hostgroup.create`: make an empty host group.
- `freeipa.hostgroup.member.add`: add existing hosts or host groups to a host
  group. It never creates a host.
- `freeipa.automember.rule.create` and `freeipa.automember.condition.add`:
  let FreeIPA put new hosts into a host group by their name.
- `freeipa.host.delete` and `freeipa.hostgroup.delete`. The approval of a host
  delete shows the host and its host groups.

Changes of sudo rules, access rules and password policies:

- `freeipa.sudocmd.create`: make a sudo command (the full path of one
  program). A sudo rule can allow only commands that exist as sudo commands.
- `freeipa.sudorule.create`, then `freeipa.sudorule.user.add`,
  `freeipa.sudorule.host.add` and `freeipa.sudorule.command.add`: who may run
  which commands with sudo, on which hosts.
- `freeipa.hbacrule.create`, then `freeipa.hbacrule.user.add`,
  `freeipa.hbacrule.host.add` and `freeipa.hbacrule.service.add`: which users
  may use which services (for example `sshd`) on which hosts.
- `freeipa.hbacrule.disable`: turn an access rule off, also the default rule
  `allow_all`.
- `freeipa.pwpolicy.set`: change a group's password policy, or the global
  one.

Changes of users, groups and roles:

- `freeipa.user.create`: make a user. The user has no password yet. No
  operation sets, changes or returns a password.
- `freeipa.user.password_expiry.set`: set the date when a user's password
  runs out. A password that an administrator sets runs out at once, so a
  service account needs this date. A date in the past is allowed, to set an
  old date back: the password then counts as run out at once.
- `freeipa.user.disable`: stop a user from logging in.
- `freeipa.group.create` and `freeipa.group.member.add`: make a user group
  and add existing users or user groups to it.
- `freeipa.role.member.add`: add existing users, user groups, hosts or host
  groups to a role. They get the rights of the role, so this change is
  marked `dangerous`.
- `freeipa.user.delete` and `freeipa.role.delete`: delete for good. Both are
  marked `dangerous`.

When FreeIPA does not make all of a change (for example a host to add does
not exist), the call fails and names what FreeIPA did not do. A sudo rule is
the one exception: a user or host name that FreeIPA does not know is kept as
an external name, and the answer lists it in `external`. No operation sets
or returns a password. `freeipa.host.create` makes a one-time join password,
but only Vault and the new machine get it.

### What the approver sees

- **A new host.** The approval shows the host name, `force`, the Vault path
  where the one-time password will go, and the line "The password goes to
  Vault. The answer holds only its path."

- **Disabling `allow_all`.** `allow_all` lets every user use every service
  on every host. The approval lists the other enabled access rules: after the
  change, only they let users in. When the list is empty, the approval says
  that no IPA user can log in to any host that uses IPA.
- **A user delete.** The approval lists the groups and roles the user
  leaves.
- **A role delete, or new role members.** The approval lists the privileges
  of the role. For a delete it also lists the members who lose them.
- **The global password policy.** A change without a group, or for the
  group name `global_policy`, is for the global policy. The approval says
  so: it applies to every user whose groups have no password policy of
  their own.

## Step 1: make an IPA user for MEHO

Use a separate IPA user, not `admin`. On a host enrolled in the domain, as an
IPA admin:

```bash
ipa user-add meho-svc --first=MEHO --last=Service --password
ipa user-mod meho-svc --password-expiration=20271231000000Z
```

The second command matters: a password set by an admin runs out at once.

FreeIPA lets every logged-in user read most users, groups and hosts. Check in
step 5 that each read works with this user. If a read fails with an access
error (`ACIError`), give the user a role with the matching read permission.

### Rights for the writes

A user may change only what its roles allow. Skip this part if MEHO should
only read. For the host writes, give MEHO's user a role with these
privileges. FreeIPA has them built in.

| Writes | Privilege |
| --- | --- |
| add a host with a one-time join password | `Host Administrators` (it holds `System: Add Hosts` and `System: Manage Host Enrollment Password`) |
| create a host group, add members, delete a host group | `Host Group Administrators` |
| delete a host | `Host Administrators` (it may also revoke the host's certificates) |
| delete a host that has services, for example `HTTP/web01.example.test` | also `Service Administrators`: FreeIPA deletes the services with the host |
| sudo commands and sudo rules | `Sudo Administrator` |
| access rules (HBAC), also disabling `allow_all` | `HBAC Administrator` |
| password policies, the global one too | `Password Policy Administrator` |

```bash
ipa role-add "MEHO host writes" --desc="Host writes of MEHO"
ipa role-add-privilege "MEHO host writes" \
  --privileges="Host Group Administrators" \
  --privileges="Host Administrators" \
  --privileges="Service Administrators"
ipa role-add-member "MEHO host writes" --users=meho-svc
```

For the sudo, access rule and password policy writes:

```bash
ipa role-add "MEHO access writes" --desc="Sudo, access rule and password policy writes of MEHO"
ipa role-add-privilege "MEHO access writes" \
  --privileges="Sudo Administrator" \
  --privileges="HBAC Administrator" \
  --privileges="Password Policy Administrator"
ipa role-add-member "MEHO access writes" --users=meho-svc
```

Automember rules: FreeIPA 4.13 has no built-in privilege that may change
them. By default only members of the group `admins` may. To let MEHO's user
change them, make two permissions for the LDAP subtree of the rules, in the
same way FreeIPA builds its own:

- one with the rights add and delete, for whole rules. It names no attributes.
- one with the right write and the attributes of the conditions. A write
  right without attributes allows no change at all; FreeIPA warns about it.

`<base DN>` is your domain in LDAP form, for example `dc=example,dc=test` for
`example.test`.

```bash
ipa permission-add "MEHO add and delete automember rules" \
  --subtree="cn=automember,cn=etc,<base DN>" \
  --right=add --right=delete
ipa permission-add "MEHO change automember conditions" \
  --subtree="cn=automember,cn=etc,<base DN>" \
  --right=write \
  --attrs=automemberinclusiveregex \
  --attrs=automemberexclusiveregex \
  --attrs=description
ipa privilege-add "MEHO automember rules" --desc="Automember rules of MEHO"
ipa privilege-add-permission "MEHO automember rules" \
  --permissions="MEHO add and delete automember rules" \
  --permissions="MEHO change automember conditions"
ipa role-add-privilege "MEHO host writes" --privileges="MEHO automember rules"
```

## Step 2: get the IPA CA

IPA signs its web certificate with its own CA. Copy the CA from the server:

```bash
scp root@ipa01.example.test:/etc/ipa/ca.crt ./ipa-ca.crt
```

## Step 3: put the secret in Vault

The secret holds two keys. MEHO reads it with the caller's own Vault
identity, so the Vault policy must let your operators read this path (see
[`connector-vault-policy.md`](connector-vault-policy.md)).

```bash
vault kv put -mount=secret freeipa/ipa01 \
  username="meho-svc" \
  password="<the password from step 1>"
```

MEHO never writes the password or the session cookie into audit rows, logs,
traces or stored results.

## Step 4: add the target

```yaml
targets:
  - name: ipa01
    product: freeipa
    host: ipa01.example.test
    port: 443
    secret_ref: freeipa/ipa01
    auth_model: shared_service_account
    tls_ca_pin: |
      -----BEGIN CERTIFICATE-----
      ...the content of ipa-ca.crt...
      -----END CERTIFICATE-----
```

| Field | Value |
| --- | --- |
| `host` | the IPA server's host name; one target per IPA server |
| `tls_server_name` | only when `host` is an IP address or an alias: the server's host name |
| `tls_ca_pin` | the IPA CA from step 2 |

```bash
meho targets import ipa01.yaml
meho targets probe ipa01 --json
```

A good probe has `reachable: true`, vendor and product `freeipa`, the server
version, and in `extras` the API version and the principal of `meho-svc`.

## Step 5: check it end to end

Ask an agent, or run through the CLI:

1. `freeipa.about`: the version and `principal` match your server and user.
2. `freeipa.host.list` with a host group: the same hosts as
   `ipa hostgroup-show <group>`.
3. `freeipa.hbac.test` for one user, host and service (for example `sshd`):
   the same answer as `ipa hbactest --user=<u> --host=<h> --service=sshd`.
4. Only if MEHO should change things: `freeipa.hostgroup.create` for a test
   group. The call waits until a person approves it. After the
   approval, `ipa hostgroup-show <group>` shows the new group. Remove it with
   `freeipa.hostgroup.delete`.

## Add a new machine with a one-time join password

A new machine joins the IPA domain without a join account, and nobody sees
its password. MEHO adds the host first, with a one-time password, and
writes the password straight to Vault. The new machine reads it from Vault
once, through one approved `linux.script.run_as_root`, and joins. After the join,
the password is useless.

Before you start:

- MEHO's IPA user has the privilege `Host Administrators` (see "Rights for
  the writes").
- MEHO writes the password with the Vault login of whoever runs the
  approved call of step 1: the person who approves it in the console, with
  the CLI or through the API, or the asking agent when it runs its own
  approved call. That login needs `create` and `update` on
  `secret/data/tenants/<tenant_id>/freeipa/`. `update` matters when a host
  with the same name was made before, for example a rebuilt machine: the
  soft delete of step 4 keeps the secret's record. With the default
  per-tenant policies
  ([`connector-vault-tenant-policy.md`](connector-vault-tenant-policy.md)),
  a tenant admin has both; an operator may only read. Without these rights,
  step 1 adds the host but cannot store its password. The answer then has
  `otp_ref: null` and `vault_error`: delete the host and try again.
- The new machine has the IPA client package (`ipa-client` on RHEL) and can
  reach the IPA server.

### Step 1: add the host

```bash
meho operation call freeipa-jsonrpc-4.x freeipa.host.create --target ipa01 \
  --params '{"host": "web01.example.test"}'
```

Add `"force": true` when the IPA domain has no DNS service of its own and
the name is not in DNS yet. The call waits until a person approves
it. The answer after the approval:

```json
{
  "host": "web01.example.test",
  "created": true,
  "otp_ref": "tenants/<tenant_id>/freeipa/<IPA target id>/join/web01.example.test#otp",
  "vault_version": 1
}
```

`otp_ref` says where the password is. It is never the password. The path
names the IPA target by its id, so two targets never share a path.

The answer goes to whoever runs the approved call. When another person
approved and ran it, your own stored result has no answer: the approval
request keeps no copy of the answer of a call that makes a credential. Ask
that person for `otp_ref` and `vault_version` (they are not secret). Use
only these two values from that answer. Without them, the outcome is
unknown: delete nothing, and ask the person who ran the call.

**The host was added, but its password was not stored.** This happens when
Vault refuses the write, or when the login that ran the call was blocked
between the two steps. The host then exists, and nobody knows its password:
MEHO keeps no copy and never shows it. Delete the host and create it again.
The person who ran the call sees one of these:

- `otp_ref: null` and `vault_error` in the answer: Vault refused the write.
- The call ends with `principal_blocked` or
  `principal_block_check_unavailable`, and says that a part of the operation
  may have run. Read the host first, as in
  [Before you delete a host](#before-you-delete-a-host). If your call made
  it, a person whose login is not blocked deletes it and runs step 1 again.

### Step 2: make the new machine a Linux target

Add the new machine as a target of the Linux connector (connector
`linux-ssh-1.x`), with an SSH login that may use sudo. See
[`docs/codebase/connectors-linux.md`](../codebase/connectors-linux.md).

### Step 3: join with the reviewed script

The script is
[`join-client.sh`](../../backend/src/meho_backplane/connectors/freeipa/scripts/join-client.sh)
in the connector folder. Send its text exactly as it is in the repository:
MEHO compares it with the SHA-256 below and refuses to run a script that
does not match. `jq --rawfile` keeps the text byte for byte:

```bash
jq -n \
  --rawfile script backend/src/meho_backplane/connectors/freeipa/scripts/join-client.sh \
  --arg otp_ref "<otp_ref from step 1>" \
  '{
    "script": $script,
    "script_ref": "backend/src/meho_backplane/connectors/freeipa/scripts/join-client.sh",
    "expected_sha256": "12b4a618ab8c97661d47e927506739215dc17f8f3db39cc82aaad021f00b4490",
    "env": {"IPA_SERVER": "ipa01.example.test", "IPA_DOMAIN": "example.test", "IPA_REALM": "EXAMPLE.TEST", "IPA_HOSTNAME": "web01.example.test"},
    "secret_env": {"IPA_OTP": $otp_ref}
  }' > join-params.json
hash=$(meho operation preview linux-ssh-1.x linux.script.run_as_root \
  --target web01 --params @join-params.json --json | jq -r .preview_hash)
meho operation call linux-ssh-1.x linux.script.run_as_root --target web01 \
  --params @join-params.json --preview-hash "$hash"
```

`linux.script.run_as_root` is `destructive`, so MEHO runs it only with the
`preview_hash` of a preview of the same call. The preview shows the script
card and never the script's secrets.

- `env` holds the IPA server, the domain, the realm, and the new machine's
  host name. The approval card shows these values, so the person who
  approves sees which IPA server gets the password.
- `secret_env` gives the password to the script as `IPA_OTP`. MEHO reads it
  from Vault only when the approved call runs, and sends it to the script
  over standard input. It is never in the parameters, the approval card or
  the audit row.
- The approval card shows the script, and that it matches the reviewed
  copy.

What the script does:

1. It stops with exit code 2 when one of the four values or the password
   is missing or empty.
2. It runs `ipa-client-install --unattended` with the password and the four
   values.
3. It replaces the password with `<hidden>` in the installer's output, and
   only then prints the output.
4. It ends with the installer's exit code: 0 joined, 3 the machine is
   joined already, another number for an error.

The password is on the installer's command line on the new machine for the
few seconds of the join. This is accepted for one-time passwords only: the
password works for one join and is then useless. FreeIPA itself hides it in
its process list and in its log.

### Step 4: check, then delete the secret

1. `freeipa.host.show` for the host: `has_keytab` is true and
   `has_password` is false (`ipa host-show` prints "Keytab: True" and
   "Password: False"). FreeIPA used the password up.
2. Delete the Vault secret: `vault.kv.delete` with `path` (the part of
   `otp_ref` before `#otp`) and `versions` (the `vault_version` from step
   1). A tenant admin may do this with the default per-tenant policies.

## When something fails

| Error | Cause | Fix |
| --- | --- | --- |
| HTTP 400, the message names `tls_server_name` | the `Referer` does not name the server's own host name | set `tls_server_name`, or use the server's host name as `host` |
| login 401 `password-expired` | the IPA password of MEHO's user ran out | set a new password and a future `--password-expiration` |
| login 401 `invalid-password` | wrong user name or password in Vault | fix the secret; the next call reads it again |
| login 401 `user-locked` | too many failed logins | `ipa user-unlock meho-svc` |
| certificate check failed | `tls_ca_pin` missing or wrong | put the content of `/etc/ipa/ca.crt` into `tls_ca_pin` |
| `ACIError` on one read | the user may not read this kind of object | give the user a role with the read permission |
| `ACIError` on a write | the user's roles do not allow this change | add the privilege from "Rights for the writes" |
| `NotDone` on a write | FreeIPA did not make all of the change | the message names each member or condition and FreeIPA's reason, for example `no such entry` |
| `EmptyModlist` on `freeipa.pwpolicy.set` | the policy has these values already | nothing to do |
| `DuplicateEntry` on `freeipa.host.create` | the host exists already | see "Before you delete a host" below |
| `DNSNotARecordError` on `freeipa.host.create` | the name is not in DNS | add it to DNS, or set `force` when the IPA domain has no DNS service of its own |
| `vault_credentials_read_error` on `freeipa.host.create`, and no host was added | this install's Vault settings (another `VAULT_KV_TENANT_SCOPE_PREFIX`, or `CREDENTIAL_BACKEND=gsm`) would make `secret_env` refuse the path, so MEHO stops before any change | the join flow needs the default tenant layout in Vault |
| `otp_ref: null` and `vault_error` in the answer of `freeipa.host.create` | the host was added, but Vault refused to store its password | delete the host with `freeipa.host.delete`, give the Vault login that runs the approved call `create` and `update` on the path, and try again |
| `principal_blocked` on `freeipa.host.create`, and "A part of the operation may have run" | the login was blocked while the call ran; the host may exist, and nobody knows its password | see "The host was added, but its password was not stored" in step 1 |
| the join script ends with 2 | one of the four `env` values or the password is missing or empty | give all of them, as in step 3 |
| the join script ends with 3 | the machine is joined already | nothing to do, or leave the domain first (`ipa-client-install --uninstall`) |
| the join script ends with 1 | the installer failed; its output says why, for example that a one-time password was used already | read the output, then see "Before you delete a host" below |
| `MutuallyExclusiveError` when you add members to a rule | the rule is for every user, host, service or command (category `all`), like `allow_all` | use another rule |

### Before you delete a host

A host delete also deletes the host's services and revokes its
certificates. So read the host with `freeipa.host.show` first, and look at
two fields:

| `has_keytab` | `has_password` | What it means | What to do |
| --- | --- | --- | --- |
| true | any | a machine is joined with this host | do not delete it |
| false | true | a one-time password waits for a join, maybe from another request | delete it only when you know it is your own unused entry and you want to replace it |
| false | false | no machine is joined and no join waits; somebody can still have prepared the entry on purpose, for example in a host group | delete it with `freeipa.host.delete` only when you know it is your own unused entry and you want to replace it, then run step 1 again; otherwise ask its owner |

## References

- FreeIPA JSON-RPC usage: `doc/api/jsonrpc_usage.md` in
  [`freeipa/freeipa`](https://github.com/freeipa/freeipa).
- Engineering page: [`docs/codebase/connectors-freeipa.md`](../codebase/connectors-freeipa.md).
