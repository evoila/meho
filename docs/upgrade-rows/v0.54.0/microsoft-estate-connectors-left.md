## Note
**Action needed if you use one of these connectors.** The public image no longer contains the connectors for Windows Server (`winsrv`), Active Directory (`msad`), Microsoft Entra ID (`entra`), Windows DNS (`windns`), Windows failover clusters (`wsfc`), SQL Server (`mssql`) and Hyper-V (`hyperv`). They are part of evoila's enterprise pack. The Azure connector stays in the public image, and people can still sign in to MEHO with Entra ID or Active Directory. No schema migration belongs to this change.

## Action
If you have a target of one of these products, install the image with the enterprise pack before you upgrade, or stay on your release. Targets, grants and audit rows stay as they are. With the plain public image, a call to such a target answers that no connector is found. If you have no such target, do nothing.
