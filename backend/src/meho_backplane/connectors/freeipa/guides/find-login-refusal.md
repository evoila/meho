---
id: freeipa.access.find-login-refusal
title: Find out why a user cannot log in to a host, and give access
when_to_use: A FreeIPA (Red Hat IdM) user is refused on a host, or needs access to one.
applies_to:
  - connector: freeipa
    versions: "*"
operations:
  - freeipa.about
  - freeipa.user.show
  - freeipa.host.show
  - freeipa.hbac.test
  - freeipa.hbacrule.list
  - freeipa.hbacrule.show
  - freeipa.group.show
  - freeipa.group.member.add
  - freeipa.hbacrule.create
  - freeipa.hbacrule.user.add
  - freeipa.hbacrule.host.add
  - freeipa.hbacrule.service.add
  - freeipa.hbacrule.disable
  - freeipa.sudorule.list
---
## Find the cause

These steps only read.

1. `freeipa.about` shows that MEHO can log in.
2. `freeipa.user.show` with `uid`. `nsaccountlock` true means that the account
   is disabled. A date in the past in `krbpasswordexpiration`, when the field
   is there, means that the user must first set a new password.
3. `freeipa.host.show` with the full host name as `fqdn`. `NotFound` means
   that the host is not in the domain. `has_keytab` false means that it did
   not join yet.
4. `freeipa.hbac.test` with `user`, `host` and `service` (`sshd` for SSH).
   Read `warnings` and `errors` before `granted`.
5. When `granted` is false, call `freeipa.hbacrule.list`, then
   `freeipa.hbacrule.show` for the rule that should fit. Check
   `ipaenabledflag`, the users, the hosts and the services.

When `granted` is true, the access rules are not the cause. Look at steps 2
and 3, then at the host itself.

## Give access

Try each change with `preview_operation` first and show it to the user. Then
send the call once. It waits until a second person approves.

- **A rule for this access exists:** read its group with `freeipa.group.show`,
  then add the user with `freeipa.group.member.add`. The user gets every right
  of that group: say so.
- **No rule fits:** `freeipa.hbacrule.create`, then
  `freeipa.hbacrule.user.add`, `freeipa.hbacrule.host.add` and
  `freeipa.hbacrule.service.add`. The rule lets nobody in until it has all
  three.

Then call `freeipa.hbac.test` again.

## What goes wrong often

- `allow_all` lets every user in everywhere. While it is enabled, your own
  rules decide nothing. To test only them, give their names as `rules`.
- Before `freeipa.hbacrule.disable` on `allow_all`, test a user of every
  group that needs access. This connector cannot enable a rule again.
- A failed add can be half done: the error names who was not added, the
  others were. Read the rule or group before you try again.
- A long list comes as a link to the stored result: read all of it with
  `result_query`. `truncated: true` means that even this is not every row.
  Narrow with `text` or raise `limit`.
- No answer to a change: the state is unknown. Read the rule or group first.
- To use sudo, the user needs a rule in `freeipa.sudorule.list` and an access
  rule for the service `sudo`. SSH access alone is not enough.
- This connector sets no password and cannot enable a disabled user. A person
  does that in FreeIPA.
