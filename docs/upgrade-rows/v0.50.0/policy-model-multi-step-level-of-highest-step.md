## Note
A multi-step operation has the level of its highest step. A person approves it once, for the steps on the approval card: the operation and the steps it declares, at every level. In the run after that approval, a step or a child call on the card goes ahead with no second approval, up to `dangerous`. These steps still wait for their own approval:

- a step that is not on the card (for example a step that the operation does not declare, or the next step of a run when the person approved only one earlier step);
- a `destructive` step, also a step that its target raises to `destructive` (a target marked "high risk"): only an Admin approves it;
- a step whose every call waits: a credential call, a parameter marked "wait when set", a per-call approval, an "always wait" mark, or a policy file rule that makes it wait;
- a change of rights or of the policy inside MEHO;
- a Keycloak write in MEHO's own login realm, in `master` or in the target's admin realm. No run approval covers it, also not a Platform Admin's. Its own request is approved as a direct call: only a Platform Admin approves it;
- a step above the level on the card, when the person who approved may not approve that level.

The stored reason of such a wait starts with `run_step_keeps_own_approval` and names the rule, for example `not_on_the_approval_card`. The switch `CUSTOM_POLICY` does not change these rules.

## Action
Nothing to do. A step that waits shows up as its own approval request.
