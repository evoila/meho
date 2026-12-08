## Note
The policy gate lets an agent that acts for a person with the Reader role run `safe` operations at once. The REST and MCP call routes still ask for the Operator role, as before, so this holds where a call reaches the gate: a hosted agent run of a Reader. A Reader and the agent of a Reader still may not ask for a change. An operation that declares its effect as a read is no change at any level: a Reader's call of it gets the answer of its level. For example a Reader's `vault.kv.read` in the web console waits for a person.

## Action
Nothing to do.
