---
id: msad.group.change-membership
title: Give an account rights through a group, or take them away
when_to_use: Start here for any Active Directory task, such as access that is missing, a group change or a check of an account.
applies_to:
  - connector: msad
    versions: "*"
operations:
  - msad.user.search
  - msad.user.get
  - msad.user.password-expiry
  - msad.group.get
  - msad.group.members
  - msad.group.add-member
  - msad.group.remove-member
  - msad.domain.replication
---
The target is one domain controller. Read first: a missing right is often
a disabled account or an old password, not a missing group.

## Read

1. **Find the account.** Call `msad.user.search` with part of the name in
   `query`. It looks at the name and the SAM account name, not at the mail
   address. Then call `msad.user.get`: `Enabled` must be true.
2. **Check the login.** Call `msad.user.password-expiry`.
   `password_expired: true` stops a sign-in, whatever the groups are.
3. **Check the group.** Call `msad.group.get`. `GroupCategory` must be
   security (it can show as the number 1). A distribution group (0) gives no
   rights.
4. **Read the members.** Call `msad.group.members`. Keep this list: it is the
   way back. It shows direct members only. For a row with `objectClass`
   `group`, read that group too.

## Change

1. Preview the call with `preview_operation` and the same parameters.
2. Call `msad.group.add-member` or `msad.group.remove-member` with the group
   in `identity` and the accounts in `members`. Send only accounts that need
   the change. Both wait for approval, each time.
3. Name the group and what it gives in your request. Membership in a group
   such as Domain Admins gives full control of the domain. Ask for the
   smallest group that does the job.

## Check

1. Call `msad.group.members` again and compare it with the first list.
2. Call `msad.domain.replication`. A `LastReplicationResult` that is not 0
   means that other domain controllers may not have the change yet. A domain
   with one controller gives an empty list.
3. The user must sign in again. A session that is open keeps the old groups.

To undo, call the opposite operation with the same `members`.

Do not remove the account that MEHO signs in with from the group that gives it
access. MEHO is then locked out and cannot undo it.

## Quirks

- `identity` takes a SAM account name, a DN, a GUID or a SID. It does not take
  `user@example.com`. The SAM account name of a computer ends in `$`.
- A list or search stops at `limit` (500 when you leave it out), and `total`
  counts only the rows you got. When `total` equals `limit`, more may exist:
  raise `limit` or search for a longer part of the name.
- A very large group can make the member read fail. That is not an empty
  group.
- After a timeout, the change may still be done. Read the members before you
  repeat it.
