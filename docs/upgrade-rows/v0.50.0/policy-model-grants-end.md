## Note
**Action needed.** At the first start of 0.50, MEHO ends every live standing grant and every live run approval. Each ended row keeps the reason `policy model of release 0.50: make it again`. Agent grants stay as they are. Requests that wait for approval already end at the first start of a new release. Every call now follows the policy model of release 0.50, with no switch. See https://github.com/evoila/meho/blob/main/docs/codebase/policy.md.

## Action
Before the upgrade, list the live standing grants (`meho service-principals grants list`) and run approvals. After the upgrade, make again the ones you still need.
