---
id: argocd.app.fix-out-of-sync
title: Find out why an application is out of sync, and sync it safely
when_to_use: An ArgoCD application is OutOfSync, Degraded or Missing, or you must sync it or roll it back.
applies_to:
  - connector: argocd
    versions: "*"
operations:
  - argocd.app.list
  - argocd.app.get
  - argocd.app.diff
  - argocd.app.resource_tree
  - argocd.repo.list
  - argocd.cluster.list
  - argocd.app.sync
  - argocd.app.rollback
---
Sync and health are two things. An application can be `Synced` and still be
`Degraded`: a sync does not repair that. Steps 1 to 4 only read.

## Steps

1. **Find the application.** Call `argocd.app.list` and read `name`,
   `sync_status` and `health_status`. Copy the `name`: ArgoCD answers a wrong
   name with "permission denied", not with "not found".
2. **Read it.** Call `argocd.app.get`. Look at `status.conditions`,
   `status.operationState` (the last sync) and `spec.syncPolicy`.
3. **Read the difference.** Call `argocd.app.diff`. An item with `modified`
   true differs. Compare `normalizedLiveState` with `predictedLiveState`.
   Each state is a string that holds JSON. When `liveState` is empty or the
   string `"null"`, the object is missing in the cluster. When `targetState`
   is, the object is not in Git.
4. **Follow the cause** in the table.

| What you see | What to check next |
|---|---|
| `sync_status` is `Unknown`, or a `ComparisonError` | `argocd.repo.list` and `argocd.cluster.list`: a `connectionState` that is not `Successful`. |
| `Degraded` or `Progressing` | `argocd.app.resource_tree`: the node whose `health` is bad. Then read that object in its cluster. |
| The cluster has a change that Git does not have | Find out who made it, and why. A sync puts back what Git says. |
| Git has a change that the cluster does not have | A sync brings it in. |

## Sync

1. Show the user what step 3 found: the sync changes all of it at once.
2. Call `argocd.app.sync` with the `name`. It waits for approval. With
   `dry_run: true` it changes nothing, but it waits for approval too.
3. Leave `prune` out. With `prune: true` the sync deletes objects that are
   not in Git. Name each of them to the user first.
4. `phase` must be `Succeeded`. If not, read `message`. `timed_out: true`
   means that the sync may still run: do not send it again.
5. Check with `argocd.app.get`: the sync state is `Synced`, the health is
   `Healthy`, and `status.operationState` has a new `finishedAt`.

## Roll back

Prefer to undo the change in Git. ArgoCD refuses a rollback while automatic
sync is on. Else call `argocd.app.rollback` with an `id` from
`status.history`. That is a number, not a Git commit. It waits for approval.
Git still has the newer state, so the next sync brings that back. Change Git
too.
