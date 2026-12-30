---
id: winsrv.service.repair
title: Find out why a Windows service is down, and repair it
when_to_use: Start here for any Windows Server task, such as a service that stopped, a full disk or a server that waits for a reboot.
applies_to:
  - connector: winsrv
    versions: "*"
operations:
  - winsrv.system.uptime
  - winsrv.system.pending-reboot
  - winsrv.service.list
  - winsrv.service.get
  - winsrv.service.start
  - winsrv.service.restart
  - winsrv.service.stop
  - winsrv.storage.volume.list
  - winsrv.time.get
  - winsrv.power.reboot
---
## Find the cause

1. `winsrv.system.uptime`: a short uptime means that the server itself was
   restarted.
2. `winsrv.service.list` gives the short `Name` of each service. The other
   calls need that name, not the `DisplayName`. A long list comes as a handle:
   filter it with `result_query`.
3. `winsrv.service.get` with the `name`. The numbers mean:

| Field | Values |
|---|---|
| `Status` | 1 stopped, 2 starting, 3 stopping, 4 running, 7 paused |
| `StartType` | 2 automatic, 3 manual, 4 disabled |

4. `winsrv.storage.volume.list`: a small `SizeRemaining` stops many services.
5. `winsrv.time.get`: a clock with a wrong `source` breaks domain sign-in.
6. `winsrv.system.pending-reboot`: an update may be only half done.

MEHO cannot read the Windows event log here. When the reads show no cause, ask
a person for the log of that service before you restart it.

## Repair

Each change waits for approval. Preview it with `preview_operation` first.

1. **Start** a stopped service with `winsrv.service.start`. A disabled service
   (4) cannot start. Somebody disabled it: ask why.
2. **Restart** a running one with `winsrv.service.restart`. Its users lose
   their connection. The call also starts a stopped service.
3. **Check.** The answer must say `status: Running`. Call `winsrv.service.get`
   again a minute later: `Status` must still be 4.
4. **Reboot** only when the pending reboot is the cause. Call
   `winsrv.power.reboot` with `delay_seconds` and a `message` for the users.
   Later, `winsrv.system.uptime` must be short.

## Quirks

- When other running services depend on it, a stop or restart is refused. MEHO
  does not force it. Ask a person which ones may go down too.
- Never call `winsrv.service.stop` for the SSH service (`sshd`) or the network.
  MEHO comes in that way and could not start it again.
- For a service that belongs to a cluster, use the failover cluster connector.
  The cluster may take a stop for a fault. Move the roles away before you
  reboot a cluster node.
- `ok: true` on a reboot says only that Windows took the command.
- A slow service can pass the time limit of the call. Then the state is
  unknown: read it before you repeat the call.
