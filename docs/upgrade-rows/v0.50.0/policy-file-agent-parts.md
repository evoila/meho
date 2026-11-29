## Note
The policy file accepts the parts `limits` and `agents` also with the setting `CUSTOM_POLICY` off, and the diff and the export show them. `limits` gets one key for each kind of agent (`personal_agent`, `service_agent`; the old `personal_agent_up_to` still works), `agents` takes rules for `service_agent`, and a new part `approvals` makes approval stricter by risk level or for one operation. No call decision reads these parts yet, so every call gets the same answer as before. A stored `limits` or `agents` part that MEHO ignored while the setting was off now shows in the export.

## Action
None. Check `meho policy export` once: a part stored while `CUSTOM_POLICY` was on now shows there with the setting off too.
