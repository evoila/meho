## Note
An explicit `extras: {}` on a target that exists clears its stored extras, in the target import of the web console (`/ui/connectors/import`) and in `meho targets import --update`; up to 0.49, both kept the stored extras. An entry with no `extras` key and no key outside the target fields keeps its stored extras. A key outside the target fields goes into `extras` (both imports skip `fingerprint`), and the sent `extras` then replace the stored ones, as on main. `meho targets import` of a file with `targets: []` writes nothing and ends with success; up to 0.49, it was refused. The target import of the web console refuses an empty list.

## Action
Remove `extras: {}` from a target file whose stored extras must stay. A file that sends any `extras`, also through a key outside the target fields, must hold every stored key that must stay.
