# Govern the Windows estate and run programs in a guest

The connectors on this page are part of evoila's enterprise pack, a
commercial add-on. The public image does not have them: a call to one
answers "unknown connector". To get the pack, contact evoila.

With the pack, MEHO governs the Windows half of a datacenter through the
same **discover → list groups → search → preview → call** ladder you
learned in [Run your first operations](first-operations.md). The same
policy, approvals and audit apply.

## What the pack governs

| Area | What an agent can use |
|---|---|
| Windows Server | Services, features, local users, storage, time, reboots |
| Active Directory | Users, groups, computers, organizational units |
| Microsoft Entra ID | Reads of users, groups, admin roles and app registrations |
| Windows DNS | Zones, records, forwarders |
| Failover clusters | Nodes, groups, resources, the witness |
| SQL Server | A fixed list of reads and guarded writes, no free SQL |
| Hyper-V | Reads of hosts and VMs, power, checkpoints, export |

The versions each connector is built for are in the
[connector inventory](../reference/connectors.md#evoilas-enterprise-pack).
The setup steps, operation ids and worked examples come with the pack.

To let people sign in to MEHO with an Entra ID account you do not need the
pack. See [Entra ID](../install/login/entra-id.md).

## Run a program inside a guest

Sometimes the governed operation you need is "run this program inside that
VM" — promote a domain controller, form a cluster, verify a service on a
first-boot appliance that has no network route back to MEHO. The vSphere
connector of evoila's enterprise pack governs this with a guest-operations
family on the VM's vCenter target: list guest processes, read a guest file
or environment variable, show the guest network state, write a guest file,
and run a program. It rides VMware Tools guest operations, so it needs no
new network path to the guest.

The write operations park for a human like every other `dangerous`
operation. The guest login is read from the VM target's
secret at dispatch time and never travels in a parameter, a result, an
audit row, or a log. The approval preview shows the program path and the
*names* of environment variables, never their values.

!!! warning "Do not put a bare secret in `arguments` or `env`"

    Two surfaces must keep the *full* parameters to work: the durable
    approval request re-dispatches the exact call after a human approves,
    and — when a capture policy is on — the
    [flight recorder](flight-recorder.md) records the underlying vendor
    request. So a password typed straight into `arguments` or `env` is
    retained on those surfaces. Where a program needs a secret, pass the
    *name* of an environment variable and stage the value guest-side.

The operation ids, parameters and worked example ship with the enterprise
pack's documentation. The public image answers an in-guest call with
"unknown connector".

**Next:** [Approvals and break-glass](approvals-and-break-glass.md) — the
mechanics behind every call that waits for a person.
