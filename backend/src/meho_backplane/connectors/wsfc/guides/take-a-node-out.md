---
id: wsfc.node.maintenance
title: Take a cluster node out for maintenance and bring it back
when_to_use: Start here for any Windows failover cluster task, such as updates on a node, a role that failed or a planned move of a role.
applies_to:
  - connector: wsfc
    versions: "*"
operations:
  - wsfc.cluster.get
  - wsfc.witness.get
  - wsfc.nodes.list
  - wsfc.nodes.state
  - wsfc.nodes.pause
  - wsfc.nodes.resume
  - wsfc.nodes.evict
  - wsfc.groups.list
  - wsfc.groups.state
  - wsfc.groups.move
  - wsfc.groups.offline
  - wsfc.resources.list
---
Do one node at a time.

## Read

1. **Health.** Call `wsfc.cluster.get`. Stop when `nodes_down`,
   `nodes_paused`, `groups_failed` or `resources_failed` is not 0. Repair that
   first: `wsfc.nodes.list` shows the node, `wsfc.resources.list` the failed
   resource.
2. **Votes.** Call `wsfc.witness.get`. With `quorum_type` `NodeMajority` there
   is no witness, and `online: false` is normal. With any other type, `online`
   must be true. In a cluster of two nodes, do not go on without a witness.
3. **Roles.** Call `wsfc.groups.list` and keep it. `OwnerNode` shows where each
   role runs now.
4. **SQL Server.** An availability group is a role too. A person must fail it
   over in SQL Server first. Never use `wsfc.groups.move` for it: the cluster
   does not know if the copies are in step.

## Take the node out

Each change waits for approval. Preview it with `preview_operation` first.

1. Call `wsfc.nodes.pause` with the node in `name`. It moves the roles away
   (`drain` is true when you leave it out). Clients can lose their connection
   for a moment.
2. The call comes back before the roles have moved. Call `wsfc.groups.list`
   until no role has this `OwnerNode`.
3. A role stays: read `wsfc.resources.list`, then move it with
   `wsfc.groups.move`. Do not use `wsfc.groups.offline`: that is an outage.
4. Now do the maintenance. When MEHO reaches the cluster through this node,
   use a target for another node to watch it.

## Bring it back

1. `wsfc.nodes.state` must say `Paused`. `Down` means that the node or its
   cluster service is not up yet.
2. Call `wsfc.nodes.resume` with `failback`: `NoFailback` leaves the roles where
   they are, `Immediate` moves them back now.
3. Call `wsfc.cluster.get`. `nodes_up` must equal `nodes_total`. Compare
   `wsfc.groups.list` with the first list. Only then take the next node.

## Quirks

- In the lists, `State` can be a number. For the word, call
  `wsfc.nodes.state` or `wsfc.groups.state` with the `name`.
- Write a role name in full, such as `SQL Server (MSSQLSERVER)`.
- `wsfc.nodes.evict` throws the node out of the cluster. It is not a step of
  maintenance.
- After a timeout, the move may still go on. Read the state before you repeat
  the call.
