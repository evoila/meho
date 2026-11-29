## Note
An explicit `extras: {}` on a target that already exists now clears its stored extras, in the target import of the web console (`/ui/connectors/import`) and in `meho targets import --update`; before, both kept the stored extras. A target without the `extras` key keeps its stored extras, as before. `meho targets import` of a file with `targets: []` now writes nothing and ends with success; before, it was refused. The console target import still refuses an empty list.

## Action
Remove `extras: {}` from a target file whose stored extras must stay.
