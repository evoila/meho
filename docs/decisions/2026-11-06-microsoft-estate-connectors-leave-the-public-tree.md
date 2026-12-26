# The Microsoft estate connectors leave the public tree (decision)

**Status:** decided by the program owner on 6 November 2026
**Date:** 2026-11-06
**Changes:** the "commodity connectors" list and the open point about
`entra` in [evoila's own connectors leave the public repository](2026-10-28-own-connectors-leave-the-public-tree.md)

## The decision in short

The connectors for the Microsoft estate are part of evoila's enterprise
pack. They leave this public repository and the public image:

| Folder | Product |
|---|---|
| `winsrv` | Windows Server |
| `msad` | Active Directory |
| `entra` | Microsoft Entra ID (Microsoft Graph) |
| `windows_dns` | Windows DNS Server |
| `wsfc` | Windows failover clusters |
| `mssql` | SQL Server |
| `hyperv` | Hyper-V |

Their PowerShell helper (`connectors/_shared/pwsh.py`), the Hyper-V source
of the inventory, their tests and their docs pages leave with them.

## What stays public

- The shared SSH code, and every connector that is not in the table.
- `connectors/_shared/microsoft_login.py`, because the Azure connector
  uses it.
- The code that reads one Windows Server for the inventory
  (`connectors/inventory/source_hosts.py`). MEHO shows its operation only
  when the Windows Server connector is loaded as a package.
- People can still sign in to MEHO with Entra ID or Active Directory. That
  is a login setting, not a connector.

## Azure

`azure` is still in the public tree. It moves as its own step, after this
one. Nothing here changes that.

## The order

1. A full MEHO release goes out with the connectors still in it.
2. The connector packages take a last copy of the code at that release tag,
   and are released.
3. One plain commit removes the folders here. No history is rewritten and
   no tag moves.
4. The next MEHO release is the first public image without them.

So an install that uses the enterprise pack always has the connectors.

## What this costs

- An install that runs the plain public image and uses one of these
  connectors loses it with the release of step 4. It needs the enterprise
  pack, or it stays on the release before.
- Connector ids and operation ids do not change. Targets, grants and audit
  rows stay as they are.
