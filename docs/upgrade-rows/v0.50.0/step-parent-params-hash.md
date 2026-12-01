## Note
Before a step of a multi-step operation runs after approval, MEHO checks its whole stored parent operation (operation id, params, saved state and saved steps) against a check value made when the step's request was stored (new column `approval_request.resume_parent_params_hash`, migration `0197`). A step request stored before this release has no such value: MEHO does not run it and answers with `approval_resume_params_unavailable`. A call refused because the encrypted one-time store has no valid key now writes a `denied` row in the audit log, also for a step.

## Action
After the upgrade, ask again for each step of a multi-step operation that was waiting for approval or approved and not yet run.
