## Note
At the first start of 0.50, a per-operation edit with "approval on" becomes a raise of the risk level to `destructive`, so every call of that operation needs a person. A `destructive` call must send the hash of its preview: a call of an operation that has no preview with the "what else is affected" part is refused while the raise is there. A new "approval on" edit is stored the same way. An edit with "approval off" is cleared; its risk level stays. A new "approval off" edit stores nothing and ends the raise.

## Action
Check your per-operation edits after the upgrade. Where `destructive` is too strict, set the risk level you want instead, or name the operation under `approvals.operations` of the policy file: then every call of it waits for a person at its own level.
