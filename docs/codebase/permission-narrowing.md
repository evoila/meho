# Permission restrictions of a session, a run or a login client

One row of `permission_narrowing` restricts what one caller of one tenant
may call. It only refuses. It never gives a right, and a call it allows
still waits for approval as before.

There is no route, command or console page that writes a row yet. The table
and the check are the shared part that those will use.

## Whom a row holds for

| `bound_to` | `bound_value` | Where MEHO takes it from |
|---|---|---|
| `session` | the `sid_hash` that the audit rows show | the `sid` claim of the checked token |
| `client` | a login client id, for example the login of a gateway | the `azp` or client id of the checked token, or the agent of a hosted run |
| `agent_run` | the id of a hosted agent run | MEHO made the run. The row also holds for every run that this run starts |

No header and no tool argument counts, also not `Mcp-Session-Id`,
`Meho-Session-Id` or `Meho-Work-Ref`. So a caller cannot leave one out to
lose a restriction. A person who signs in again has a new session: to
restrict them for longer, bind the row to the login client.

## What a row limits

- `allowed_ops`: operation ids, with `*` as in an agent grant. Upper and
  lower case count.
- `allowed_targets`: target **ids**. A call with no target is refused.
- `allowed_connectors`: names as in the connector list of an MCP profile
  (`vmware-rest` counts for `vmware-rest-9.0`). The connector of the call
  and the connector of its target must both be in the list.
- `max_safety_level`: `safe`, `caution` or `dangerous`, compared with the
  level in force. The database refuses `destructive`, so a restricted caller
  makes no destructive call, with or without an approval.

A list that is `NULL` is no limit. An empty list allows nothing, and so does
a list MEHO cannot read. When several rows hold for a call, each must allow
it.

## When it is checked

`decide_call` asks `check_narrowing` (`operations/narrowing.py`) after it
knows the level in force and before any standing grant, run approval or
agent rule can let the call run. The audit row names the rule
`model:narrowed`, and the answer has the code `permission_narrowed`.

Each step of a multi-step operation is checked when it runs. A multi-step
operation that declares a step outside `allowed_ops` is refused before
anything runs.

## When a restriction ends

A row ends when `revoked_at` is set or `expires_at` has passed. Its caller
may then call nothing, until it has another row that holds. Only deleting
the row takes the restriction away.

An approval request records the restrictions it was asked under, in the
record of who asked. No answer shows them. When the approved call runs,
`approved_run_refusal` asks the policy gate with that record. If one of them
ended or was deleted, the call does not run, whoever approved it and
whichever way it runs. A new and wider restriction does not bring the old
request back: the caller asks again.

The policy decision hands on which restrictions it checked the call against
(`RuleStamp.restrictions`). Each of them must still hold when the request is
stored. If one ended or was deleted since, the call is refused with
`permission_narrowed` and no request is stored, also when the caller has
another restriction that holds.

Two sign-in sessions or two login clients never share a waiting request, with
or without a retry key. Else a restriction set later for the second one would
not stop its call.

A request that does not say what it was asked under (made before this
release, or its record leaves a field out) runs as before, unless the tenant
has any restriction. Then it is refused. No later call gets such a request
back.

## Limits

The check covers operation calls and their steps. It does not cover other
tools and routes, such as making a schedule or a sensor.
