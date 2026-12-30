---
id: hyperv.vm.change-with-checkpoint
title: Change a Hyper-V VM with a way back
when_to_use: Start here for any Hyper-V task, such as an update inside a VM, a VM that is down or old checkpoints that fill a disk.
applies_to:
  - connector: hyperv
    versions: "*"
operations:
  - hyperv.vms.list
  - hyperv.vms.state
  - hyperv.vms.config
  - hyperv.disks.vm.list
  - hyperv.checkpoints.list
  - hyperv.checkpoints.create
  - hyperv.checkpoints.revert
  - hyperv.checkpoints.delete
  - hyperv.power.start
  - hyperv.export.vm
---
A checkpoint is a short-term way back. It is not a backup: it is on the same
disks as the VM.

## Read

1. **Find the VM.** Call `hyperv.vms.list`. One target is one host. In a
   cluster, the VM may run on another one.
2. **Read its state.** Call `hyperv.vms.state`. `Heartbeat` is null when the
   guest does not report.
3. **Read its disks.** Call `hyperv.disks.vm.list`. Stop when `DiskNumber` is
   set (a physical disk) or `SupportPersistentReservations` is true (a shared
   disk): a checkpoint does not save these.
4. **Read old checkpoints.** Call `hyperv.checkpoints.list`. Ask whose they are
   before you add one.
5. **Read the kind.** `hyperv.vms.config` shows the `CheckpointType`. A
   production one saves the disks only, a standard one also the memory. With
   `Disabled`, stop.

Do not use a checkpoint for a domain controller or for one member of a group
that copies data between its members. Going back can break the group.

## Change

Each change below waits for approval. Preview it with `preview_operation` first.

1. **Create it.** Call `hyperv.checkpoints.create` with a new, clear
   `checkpoint_name`. Two checkpoints can have the same name, and a later call
   by name could take both.
2. Check it with `hyperv.checkpoints.list`. Then do your change.
3. **It works:** call `hyperv.checkpoints.delete` within days. This keeps the
   VM as it is now and joins the disk files. Until then the files grow and can
   fill the host's disk.
4. **It does not work:** call `hyperv.checkpoints.revert`. Everything written
   since the checkpoint is lost, and MEHO cannot undo that. The VM can be off
   afterwards: read `hyperv.vms.state` and call `hyperv.power.start`. The
   checkpoint is still there: delete it in the end.

## Quirks

- `vm_name` is one exact name, no `*`. When two VMs have the same name, stop
  and ask: MEHO cannot tell them apart.
- After a delete, joining the files goes on for a while. Look at `Status` in
  `hyperv.vms.state`, and wait for the end before the next change.
- Never delete `.avhdx` files by hand.
- For a copy that lasts, use `hyperv.export.vm` to a folder on another disk. It
  blocks until it is done: set `timeout_seconds` for a big VM.
- After a timeout the call may still have worked. Read the checkpoints and the
  state before you repeat it.
