## Note
A request approved on v0.49 whose decision records no role of the person who approved it, or whose approval card has no level (`safety_level` and `registered_level`), does not go ahead after the upgrade. A request made on v0.49 whose approval card has no readable record of who asked does not let the later steps of its run go ahead. A request made on v0.49 has no `registered_level` on its approval card, so it needs a new request, also when a person approves it after the upgrade. A request made on v0.49 has no record of its target and its per-call host, so it does not run after the upgrade, also when a person approves it then: MEHO answers `target_not_recorded`.

## Action
Ask for it with a new request.
