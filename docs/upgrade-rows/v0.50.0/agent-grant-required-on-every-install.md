## Note
From release 0.50 an agent login with no matching grant is refused on every install, on every risk level, also `safe`, with the code `agent_no_grant`. The setting `AGENT_GRANT_REQUIRED` is gone: MEHO does not read it. The upgrade hands out no grant and removes none. Registering an agent always needs a starting grant pick (`--grants`).

## Action
Before the upgrade, make a grant for each agent that must keep working (`meho agent grant create --principal agent:<name> --op <pattern> --verdict <verdict>`, or in the console under Agents). Remove `AGENT_GRANT_REQUIRED` from your install settings (for example from `extraEnv` in your values file).
