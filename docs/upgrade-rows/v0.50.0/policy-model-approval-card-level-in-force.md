## Note
The approval request of a waiting call stores the risk level in force of that call. So a call that its target raises to `destructive` (a change of rights or a credential write on a target marked high risk, or inside MEHO) is approved only by an Admin. The card keeps the level of the operation itself in `registered_level`. An agent login or a service login whose role is below the role an operation needs waits for a person who has that role: no agent rule, no standing grant and no run approval lets such a call run.

## Action
Nothing to do. When an Operator can no longer approve a request, ask an Admin.
