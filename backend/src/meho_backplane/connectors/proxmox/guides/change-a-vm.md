---
id: proxmox.vm.safe-change
title: Find, check and change a Proxmox VM or container
when_to_use: Start here for any Proxmox VE task, and before you start, stop, clone or snapshot a guest.
applies_to:
  - connector: proxmox
    versions: "*"
operations:
  - proxmox.about
  - proxmox.api.get
  - proxmox.api.write
  - proxmox.task.status
  - proxmox.api.get_secret
---
Paths are relative: `cluster/resources`, never `/api2/json/...`. Query values
go in `query`, not in the path.

## Find it

1. `proxmox.about` gives the version and the `nodes` with their `status`.
2. `proxmox.api.get` with `path: cluster/status`. In the row with
   `type: cluster`, `quorate` must be 1. Without it, changes fail. A single
   server has no such row.
3. `proxmox.api.get` with `path: cluster/resources` and
   `query: {"type": "vm"}` lists all guests. Keep `node`, `vmid`, `name` and
   `type`: `qemu` is a VM, `lxc` a container. The `type` and the `node` are
   part of every path below. A long list comes as a link to the stored
   result: read all of it with `result_query`.
4. `proxmox.api.get` with `path: nodes/{node}/{type}/{vmid}/status/current`.
   Read `status`. A `lock`, such as `backup` or `migrate`, means that another
   task works on it: wait.

## Change it

1. Choose `method`, `path` and `body`. Try them with `preview_operation` and
   show them to the user. Then call `proxmox.api.write` once:

| Task | `method` and `path` |
|---|---|
| Start | POST `nodes/{node}/{type}/{vmid}/status/start` |
| Shut down cleanly | POST `nodes/{node}/{type}/{vmid}/status/shutdown` |
| Snapshot | POST `nodes/{node}/{type}/{vmid}/snapshot`, `body` with `snapname` |
| Clone | POST `nodes/{node}/{type}/{vmid}/clone`, `body` with `newid` |

2. It waits for approval. Follow the next step in the answer; do not send
   the call a second time.
3. The answer has `upid` and `node`. The job only started. Call
   `proxmox.task.status` with both and `wait: true`.
4. Done means `status: stopped` and `exitstatus: OK`. Any other `exitstatus`
   is an error text. `timed_out: true` means that it still runs: ask again.
5. Read `status/current` again.

## What goes wrong often

- No answer to a change: the state is unknown. Read `status/current` and
  `path: nodes/{node}/tasks` before you try again.
- `status/stop` cuts the power. Use `status/shutdown` first.
- An empty list can mean that the login may not see the guests. It does not
  prove that there are none.
- A guest can move to another node. Read `cluster/resources` again before
  each change.
- `proxmox.api.get` refuses paths that can hold a secret and names
  `proxmox.api.get_secret`. A person approves each of those calls. Ask only
  when the task needs it.
