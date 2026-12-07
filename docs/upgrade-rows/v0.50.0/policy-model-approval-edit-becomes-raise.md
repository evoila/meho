## Note
At the first start of 0.50, a per-operation edit with "approval on" becomes a raise of the risk level to `destructive`, so every call of that operation waits for a person. An edit with "approval off" is cleared; its risk level stays.

## Action
Check your per-operation edits after the upgrade. Where `destructive` is too strict, set the risk level you want instead.
