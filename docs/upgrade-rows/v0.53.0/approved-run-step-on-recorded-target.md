## Note
A step of an approved multi-step run goes ahead under that approval only on the target recorded with the request: the same target, with the same connection settings and host as at the approval. A step on any other target, also one found by a name in the params, waits for its own approval with the rule `not_on_the_recorded_target`.

## Action
None.
