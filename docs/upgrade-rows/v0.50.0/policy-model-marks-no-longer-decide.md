## Note
For an operation that declares its facts, the "approve each call" mark and the root shell mark no longer decide whether a call waits. The risk level in force decides. A connector package operation that leaves out one of its facts keeps the old rule: such a mark makes it at least `dangerous`.

## Action
Where an operation must wait on every call, raise its risk level to `destructive` with a per-operation edit, or name it in the `approvals` part of the policy file.
