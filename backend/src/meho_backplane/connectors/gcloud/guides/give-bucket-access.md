---
id: gcloud.bucket.give-access
title: Give an account access to a storage bucket, or take it away
when_to_use: A service account, person or group needs a role on a Google Cloud Storage bucket, or gets "permission denied" there.
applies_to:
  - connector: gcloud
    versions: "*"
operations:
  - gcloud.about
  - gcloud.iam.service_accounts.list
  - gcloud.iam.policy.read
  - gcloud.storage.buckets.read
  - gcloud.storage.buckets.access.add
  - gcloud.storage.buckets.access.remove
---
Give the smallest role, on one bucket, to one account. Steps 1 to 4 only read.

## Names

- `bucket` is the plain name: `example-backups`, without `gs://`.
- `member` has its kind in front: `serviceAccount:`, `user:` or `group:`, and
  then the email address.
- `role` is the full name: `roles/storage.objectViewer` to read,
  `roles/storage.objectAdmin` to read, write and delete.

## Steps

1. **Check the project.** Call `gcloud.about`. `project_id` must be the one
   you mean and `lifecycle_state` must be `ACTIVE`. One target is one project.
2. **Find the account.** Call `gcloud.iam.service_accounts.list` and copy the
   `email`. Stop when `disabled` is true: a role does not help then. A long
   list comes as a link to the stored result: read it with `result_query`.
   An account of another project is not in this list.
3. **Read the bucket.** Call `gcloud.storage.buckets.read`. `access` shows
   each `role` with its `members`. Note a `condition`: such a role works only
   in some cases.
4. **Read the project roles.** Call `gcloud.iam.policy.read`. A role on the
   project counts for its buckets too. The account may have access already.
5. **Give the role.** Call `gcloud.storage.buckets.access.add` with `bucket`,
   `role` and `member`. It waits for approval. `added: false` means that the
   account already had the role.
6. **Check it.** Read the bucket again. Then test with the account itself.
   Google can need some minutes until a new role works.

## Take it away

Call `gcloud.storage.buckets.access.remove` with the same three values. It
waits for approval. First make sure that no job still uses the role. Then
look at these:

- `still_has_role_with_condition: true`: the account keeps the role through
  a rule with a condition. MEHO does not change that rule.
- A role on the project still gives access. Step 4 shows it.
- Do not remove a group that MEHO's own login needs. MEHO cannot see that.

## When it fails

- **The policy changed after MEHO read it:** someone else was faster and
  nothing was changed. Read the bucket again, then send the call again.
- **`allUsers` and `allAuthenticatedUsers`** are refused. They would make the
  bucket public. Do not look for a way around it.
- **Permission denied for MEHO:** its own service account lacks a role. Tell
  the user what the error says. Do not try again.
- **A list fails:** MEHO never gives a part of a list as if it were all of
  it. The answer is unknown, not empty.
- **No answer to a write:** read the bucket before you repeat it.
